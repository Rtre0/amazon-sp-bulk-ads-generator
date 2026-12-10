/**
 * v7 前端验收：用真实 Vue 3 运行时在 jsdom 中跑 static/index.html，
 * 重点验证「刷新品名匹配」按钮的两个自研增强点：
 *   1. 作用于【全部已加载店铺】（而非仅当前店铺）
 *   2. 保留【手动改名】的品名，且改回自动名后徽标自动消失
 *
 * 运行：node tests/test_6_frontend_refresh.js
 * 依赖：jsdom（受管 node 工作区）+ tests/_vendor/vue.global.prod.js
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
const SHOPS = {
  '店铺C-JP': {
    median_price: 2000,
    total_parents: 2,
    products: [
      { parent_sku: 'mj355', product_name: '压泥器', raw_name: 'FryWare 2個 マッシャー ステンレス製',
        child_count: 3, avg_price: 1980, median_ratio: 0.99, image_url: '', selected: true, assigned_budget: 100 },
      { parent_sku: 'llc16', product_name: '塑料袋', raw_name: 'FryWare ビニール袋 鮮度保持袋',
        child_count: 1, avg_price: 1500, median_ratio: 0.75, image_url: '', selected: true, assigned_budget: 100 },
    ],
  },
  '店铺D-JP': {
    median_price: 3000,
    total_parents: 1,
    products: [
      { parent_sku: 'k001', product_name: '折叠桌', raw_name: '折りたたみテーブル 大型',
        child_count: 2, avg_price: 3200, median_ratio: 1.07, image_url: '', selected: true, assigned_budget: 100 },
    ],
  },
};

// 模拟服务端词库（刷新后应得到的结果）
const REMATCH_TABLE = {
  '店铺C-JP||mj355': '压泥器',
  '店铺C-JP||llc16': '塑料袋',
  '店铺D-JP||k001': '折叠桌',
};

const fetchLog = [];
const fetchBodies = [];
let delayAdCopyPreview = false;

// ---------------------------------------------------------------- 产品总览造数据（v2.25）
// 三个父体刚好覆盖三种典型情况：出单且填了成本、零单仍在烧广告、有单但 ACOS 偏高
const BOARD_ROWS = [
  { parent_sku: 'rs175', parent_asin: 'B0RS175AAA', msku: 'rs175-BK',
    title: '矮桌 折叠 轻量', raw_title: '折りたたみテーブル 軽量 矮桌', image_url: '',
    status_label: '在售', child_count: 2, price: 2000,
    ad_cost: 900, qty: 4, orders: 3, yday_cost: 120, today_cost: 60,
    sales: 6000, sales_estimated: false, ad_sales: 6000,
    acos: 0.15, tacos: 0.15, unit_cost: 0, has_cost: false,
    profit: 3100, profit_base: 3100, profit_rate: 0.5167, profit_source: 'sellfox' },
  { parent_sku: 'rs999', parent_asin: 'B0RS999BBB', msku: 'rs999-WH',
    title: '置物架 三层', raw_title: '収納ラック 3段 置物架', image_url: '',
    status_label: '在售', child_count: 1, price: 1500,
    ad_cost: 320, qty: 0, orders: 0, yday_cost: 30, today_cost: 0,
    sales: 0, sales_estimated: false, ad_sales: 0,
    acos: null, tacos: null, unit_cost: 0, has_cost: false,
    profit: -320, profit_base: -320, profit_rate: null, profit_source: 'sellfox' },
  { parent_sku: 'rs888', parent_asin: 'B0RS888CCC', msku: 'rs888-GY',
    title: '收纳箱 大容量', raw_title: '収納ボックス 大容量 收纳箱', image_url: '',
    status_label: '停售', child_count: 1, price: 4000,
    ad_cost: 3000, qty: 2, orders: 1, yday_cost: 200, today_cost: 0,
    sales: 8000, sales_estimated: false, ad_sales: 8000,
    acos: 0.375, tacos: 0.375, unit_cost: 0, has_cost: false,
    profit: 5000, profit_base: 5000, profit_rate: 0.625, profit_source: 'sellfox' },
];
const BOARD_SUMMARY = {
  total: 3, sold: 2, zero_qty: 1, burn_no_sale: 1, wasted_cost: 320,
  total_cost: 4220, total_sales: 14000, with_cost: 0, profit: 7780,
  profit_rate: 0.5557, today_cost: 60, yday_cost: 350,
};

function makeFetch() {
  return async (url, opts = {}) => {
    const u = String(url);
    fetchLog.push(u);
    fetchBodies.push({ url: u, body: opts.body || '' });
    const json = (obj, ok = true) => ({
      ok,
      status: ok ? 200 : 400,
      json: async () => obj,
      blob: async () => new Blob([JSON.stringify(obj)]),
    });

    if (u.endsWith('/api/dictionary/stats')) return json({ total_count: 362 });
    if (u.endsWith('/api/dictionary')) return json({ count: 362, blacklist_size: 49, path: 'data/ja_zh_dict.json', entries: [] });
    if (u.endsWith('/api/analyze')) return json({ shops: JSON.parse(JSON.stringify(SHOPS)), header_row: 0, resolved_columns: {} });
    if (u.endsWith('/api/dictionary/rematch')) {
      const body = JSON.parse(opts.body || '{}');
      const matched = {}, hit = [], miss = [];
      (body.items || []).forEach(it => {
        const v = REMATCH_TABLE[it.key];
        if (v) { matched[it.key] = v; hit.push(it.key); }
        else { matched[it.key] = '兜底名'; miss.push(it.key); }
      });
      return json({ matched_names: matched, hit_skus: hit, miss_skus: miss,
                    matched_count: Object.keys(matched).length, hit_count: hit.length,
                    miss_count: miss.length, dict_total: 362 });
    }
    if (u.endsWith('/api/ad-copy/preview')) {
      const payload = {
        ok: true,
        rows: [{ parent_sku: 'rs175', product_name: '矮桌', image_url: '', orders: 3, qty: 4,
                 cancelled: 1, child_count: 2, tier: 'low', tier_label: '1-3 条 · 优先放量',
                 campaign_count: 1, enabled_count: 1, paused_count: 0,
                 ad_cost: 900, ad_orders: 5, ad_sales: 6000,
                 campaigns: [{ campaign_id: '111', name: 'rs175矮桌-手动-广泛ちゃぶ台',
                               state: 'enabled', state_label: '已开启', type_label: '手动',
                               strategy: 'manual', daily_budget: '800', default_bid: '20',
                               product_count: 2, keyword_count: 1, targeting_count: 0,
                               auto_bid_count: 0, config_note: '',
                               performance: { impressions: 1000, clicks: 50, ad_cost: 900,
                                              ad_orders: 5, ad_sales: 6000, ctr: 5, cpc: 18,
                                              acos: 15, roas: 6.67 } }] }],
        summary: { parents: 1, campaigns: 1, orders: 3, qty: 4, cancelled: 1,
                   tiers: { none: 0, low: 1, mid: 0, high: 0 } },
        sync: { synced_at: '2026-12-03 09:00:00', expires_at: '2026-12-03 15:00:00',
                ttl_seconds: 21600, age_seconds: 30, fresh: true,
                source: 'local', pending_verify: 0 },
        warnings: [],
      };
      if (delayAdCopyPreview) return new Promise(resolve => setTimeout(() => resolve(json(payload)), 250));
      return json(payload);
    }
    if (u.endsWith('/api/ad-copy/copy')) {
      return json({
        ok: true, created: 1, failed: 0, total: 1, local_saved: true,
        sync: { synced_at: '2026-12-03 09:05:00', expires_at: '2026-12-03 15:05:00',
                ttl_seconds: 21600, age_seconds: 0, fresh: true,
                source: 'local_update', pending_verify: 1 },
        results: [{ success: true, campaign_id: '111', source_campaign_id: '111',
                    new_campaign_id: '222',
                    source_name: 'rs175矮桌-手动-广泛ちゃぶ台',
                    campaign_name: 'rs175矮桌-手动-广泛ちゃぶ台_复制1' }],
        failures: [],
      });
    }
    if (u.endsWith('/api/ad-copy/create-auto-ad')) {
      const body = JSON.parse(opts.body || '{}');
      return json({
        ok: true, shop_id: body.shop_id, parent_sku: body.parent_sku,
        campaign_name: body.campaign_name || '自动活动',
        success: true, campaign_id: '333', product_count: 2,
        daily_budget: body.daily_budget, default_bid: body.default_bid,
        strategy: body.strategy || 'Fixed bid', campaign_site: body.campaign_site || 'amazonAll',
        errors: [], local_saved: true,
        summary: { total: 1, success: 1, failed: 0 },
        results: [{ success: true, campaign_id: '333', campaign_name: body.campaign_name,
                    parent_sku: body.parent_sku, product_count: 2 }],
      });
    }
    // ---- 产品总览 v2.25 ----
    if (u.includes('/api/product-board/rows')) {
      const q = new URL(u, 'http://x').searchParams;
      const rows = JSON.parse(JSON.stringify(BOARD_ROWS));
      if (q.get('coverage') === '1') {
        // 广告状态要翻全店活动，单独一路返回
        rows.forEach(r => {
          const on = r.parent_sku === 'rs175';
          // rs999 开过又关了；rs888 从来没开过 —— 正好覆盖两种「没在跑」
          r.ad_state = on ? 'enabled' : (r.parent_sku === 'rs999' ? 'paused' : 'none');
          r.ad_enabled = on;
          r.auto_count = on ? 1 : 0;
          r.manual_count = on ? 1 : 0;
          r.other_count = 0;
          r.ad_total = on ? 2 : 0;
          r.business_count = on ? 1 : 0;
          r.campaigns = on ? [{ campaign_id: '111', name: 'rs175矮桌-手动-广泛', state: 'enabled' }] : [];
          // 开启花费：只算还开着的活动（rs175 两条在跑共 900）
          r.ad_cost_on = on ? 900 : 0;
          // 活动名里的品名：rs175 有、rs888 没有（要退回商品库标题）
          r.campaign_title = on ? '窗子' : (r.parent_sku === 'rs999' ? '垃圾桶' : '');
        });
      }
      return json({
        ok: true, shop_id: q.get('shop_id'),
        period: { preset: q.get('preset') || 'last30',
                  start: q.get('start') || '2026-11-10',
                  end: q.get('end') || '2026-12-09',
                  days: 30, label: '2026-11-10 ~ 2026-12-09' },
        rows, summary: BOARD_SUMMARY, warnings: [], cached: false,
        generated_at: '2026-12-09T10:30:00',
      });
    }
    // 全店活动明细：一次拉完，按父 SKU 分好；展开行要优先读这份本地数据
    if (u.includes('/api/product-board/campaigns-all')) {
      return json({
        ok: true, shop_id: '563248', cached: false,
        generated_at: '2026-12-09T10:30:00', total: 2, campaigns_fetched: 2,
        by_parent: {
          rs175: [
            { campaign_id: '111', name: 'rs175_窗子_手动', state: 'enabled',
              state_label: '已开启', type_label: '手动', targeting_type: 'manual',
              ad_cost: 700, ad_orders: 4, ad_sales: 5000 },
          ],
          rs888: [
            { campaign_id: '881', name: 'rs888_手动浮漂_低客单_20261010',
              state: 'enabled', state_label: '已开启', type_label: '手动',
              targeting_type: 'manual', ad_cost: 120, ad_orders: 0, ad_sales: 0 },
            { campaign_id: '882', name: 'rs888_旧活动_自动', state: 'paused',
              state_label: '已暂停', type_label: '自动', targeting_type: 'auto',
              ad_cost: 500, ad_orders: 0, ad_sales: 0 },
          ],
        },
      });
    }
    if (u.includes('/api/product-board/campaigns')) {
      const q = new URL(u, 'http://x').searchParams;
      const sku = q.get('parent_sku');
      // rs777 用来模拟「服务端缓存说在跑、实际已全暂停」
      if (sku === 'rs777') {
        return json({
          ok: true, shop_id: '563248', parent_sku: sku,
          campaigns: [
            { campaign_id: '771', name: 'rs777-旧活动A', state: 'paused',
              state_label: '已暂停', type_label: '自动', targeting_type: 'auto',
              daily_budget: '100.0000', ad_cost: 3000, ad_orders: 0, ad_sales: 0 },
            { campaign_id: '772', name: 'rs777-旧活动B', state: 'paused',
              state_label: '已暂停', type_label: '自动', targeting_type: 'auto',
              daily_budget: '100.0000', ad_cost: 2000, ad_orders: 0, ad_sales: 0 },
          ],
        });
      }
      return json({
        ok: true, shop_id: '563248', parent_sku: 'rs175',
        campaigns: [
          { campaign_id: '111', name: 'rs175矮桌-手动-广泛', state: 'enabled',
            state_label: '已开启', type_label: '手动', targeting_type: '手动',
            strategy: 'manual', daily_budget: '800', default_bid: '20',
            product_count: 2, keyword_count: 4, targeting_count: 0,
            impressions: 1000, clicks: 50, ad_cost: 700, ad_orders: 4, ad_sales: 5000,
            acos: 0.14, roas: 7.14, config_note: '' },
          { campaign_id: '222', name: 'rs175矮桌-自动', state: 'enabled',
            state_label: '已开启', type_label: '自动', targeting_type: '自动',
            strategy: 'Dynamic bids - down only', daily_budget: '500', default_bid: '18',
            product_count: 2, keyword_count: 0, targeting_count: 4,
            impressions: 600, clicks: 20, ad_cost: 200, ad_orders: 1, ad_sales: 1000,
            acos: 0.2, roas: 5, config_note: '' },
          { campaign_id: '333', name: 'rs175矮桌-手动-暂停', state: 'paused',
            state_label: '已暂停', type_label: '手动', targeting_type: '手动',
            strategy: 'manual', daily_budget: '300', default_bid: '15',
            product_count: 2, keyword_count: 1, targeting_count: 0,
            impressions: 0, clicks: 0, ad_cost: 0, ad_orders: 0, ad_sales: 0,
            acos: null, roas: null, config_note: '' },
        ],
      });
    }
    if (u.endsWith('/api/product-board/pause-ads')) {
      const body = JSON.parse(opts.body || '{}');
      const n = (body.campaign_ids || []).length || (body.parent_skus || []).length;
      return json({ ok: true, state: 'paused', total: n, success: n, failed: [],
                    message: `已暂停 ${n} 条广告活动` });
    }
    if (u.endsWith('/api/product-board/copy-ads')) {
      return json({ ok: true, created: 1, failed: 0, failures: [],
                    message: '已创建 1 条广告活动',
                    created_campaigns: [{ source_campaign_id: '111', campaign_id: '999',
                                          campaign_name: 'rs175矮桌-手动-广泛_复制1' }] });
    }
    if (u.endsWith('/api/product-board/cost')) {
      return json({ ok: true });
    }
    // 词库建议：缺词一条 + 疑似错词一条
    if (u.includes('/api/dictionary/suggest/apply')) {
      const body = JSON.parse(opts.body || '{}');
      const entries = body.entries || [];
      return json({ ok: true, imported: entries.length, purged: [],
                    dict_total: 462, names_updated: entries.length * 2 });
    }
    if (u.includes('/api/dictionary/suggest')) {
      return json({
        ok: true, shop_id: '563248', coverage_cached: true, dict_total: 461,
        suggestions: [
          { kind: 'missing', ja: 'ドラゴンボール', zh: '龙珠', old_zh: '',
            count: 2, parent_count: 2, parents: ['rs175', 'rs888'],
            sample_title: 'FryWare ドラゴンボール クリスタルボール', sample_sku: 'rs175' },
          { kind: 'wrong', ja: 'ラック', zh: '绳子', old_zh: '置物架',
            count: 1, parent_count: 1, parents: ['rs999'],
            sample_title: 'FryWare マリンロープ ブラック', sample_sku: 'rs999' },
        ],
        picks: [],
        alias: [],
        summary: { scanned: 3, no_campaign_title: 0, same: 1, missing: 2, wrong: 1,
                   pick: 0, alias: 0, missing_groups: 1, wrong_groups: 1,
                   pick_groups: 0, alias_groups: 0, affected_parents: 3 },
      });
    }
    return json({ detail: 'unhandled ' + u }, false);
  };
}

// ---------------------------------------------------------------- 构造 jsdom
const html = fs.readFileSync(HTML_PATH, 'utf8');
const vueSrc = fs.readFileSync(VUE_PATH, 'utf8').replace(/<\/script/gi, '<\\/script');
if (/<\/script/i.test(fs.readFileSync(VUE_PATH, 'utf8'))) {
  console.log('  [WARN] vue 源内出现 </script，已转义');
}

// 去掉 CDN 外链，内联本地 Vue；并在 Vue 之后、应用脚本之前插入 createApp 包装钩子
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
  // 注意：必须用「函数式替换器」——vueSrc 内含 `$'` / `$&` 等序列，
  // 用字符串替换会被 String.replace 当作替换模式解释，导致源码被截断。
  .replace(/<script src="https:\/\/unpkg\.com\/vue@3\/dist\/vue\.global\.prod\.js"><\/script>/,
           () => `<script>${vueSrc}</script>${HOOK}`);

if (patched.includes('unpkg.com/vue@3')) {
  console.log('  [FAIL] Vue CDN 标签未被替换，测试环境构造失败');
  process.exit(1);
}
if (!patched.includes('window.__vm')) {
  console.log('  [FAIL] createApp 钩子未注入');
  process.exit(1);
}

const dom = new JSDOM(patched, {
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  url: 'http://127.0.0.1:8000/',
  beforeParse(win) {
    // 关掉「进店铺自动同步广告状态」：本测试要精确控制读广告状态的时机，
    // 自动同步会在后台偷偷改行数据，断言会变成看运气。
    // 自动同步本身在 [16] 里单独测。
    win.__noAutoAdSync = true;
    win.fetch = makeFetch();
  },
});

const { window } = dom;
const sleep = (ms) => new Promise(r => setTimeout(r, ms));

(async () => {
  console.log('='.repeat(78));
  console.log('v7 前端验收：刷新品名匹配（真实 Vue 运行时 + jsdom）');
  console.log('='.repeat(78));

  const vm = window.__vm;
  if (!vm) { console.log('  [FAIL] 未能获取 Vue 组件实例'); process.exit(1); }
  await sleep(50);

  const findRefreshBtn = () =>
    [...window.document.querySelectorAll('button')].find(b => b.textContent.includes('刷新品名匹配'));

  console.log('\n[1] 顶部词库控制栏');
  const btns = [...window.document.querySelectorAll('button')].map(b => b.textContent.trim());
  check('存在「刷新品名匹配」按钮', btns.some(t => t.includes('刷新品名匹配')), JSON.stringify(btns.filter(t => t.includes('刷新') || t.includes('导入'))));
  check('存在「导入对照表 JSON」按钮', btns.some(t => t.includes('导入对照表')));
  check('未加载表格时按钮禁用', findRefreshBtn().disabled === true);

  console.log('\n[2] 解析后打 _auto_name 基线');
  // analyzeFile 是闭包内函数（未在 setup 返回列表中），走已导出的 onDrop 入口
  await vm.onDrop({ dataTransfer: { files: [new window.File(['dummy'], 'real.xlsx')] } });
  await sleep(50);
  const shops = vm.allShopsData;
  check('两个店铺均载入', Object.keys(shops).length === 2, JSON.stringify(Object.keys(shops)));
  const p355 = shops['店铺C-JP'].products.find(p => p.parent_sku === 'mj355');
  const p16 = shops['店铺C-JP'].products.find(p => p.parent_sku === 'llc16');
  const pk = shops['店铺D-JP'].products.find(p => p.parent_sku === 'k001');
  check('_auto_name 已记录', p355._auto_name === '压泥器' && p16._auto_name === '塑料袋', `${p355._auto_name}/${p16._auto_name}`);
  check('_shop 已标记', p355._shop === '店铺C-JP' && pk._shop === '店铺D-JP');
  check('初始无「手动」标记', vm.isNameManuallyEdited(p355) === false);
  check('加载表格后按钮启用', findRefreshBtn().disabled === false);

  console.log('\n[3] 手动改名 -> 徽标出现');
  p355.product_name = '手动改的压泥器';
  await sleep(30);
  check('isNameManuallyEdited 判定为 true', vm.isNameManuallyEdited(p355) === true);
  const badges = [...window.document.querySelectorAll('span')].filter(s => s.textContent.trim() === '手动');
  check('DOM 中出现「手动」徽标', badges.length === 1, `${badges.length} 个`);
  const editedInput = [...window.document.querySelectorAll('input')]
    .find(i => i.value === '手动改的压泥器');
  check('输入框变琥珀色边框', !!editedInput && editedInput.className.includes('border-amber-400'),
        editedInput ? editedInput.className.slice(0, 60) : '未找到输入框');

  console.log('\n[4] 点击刷新：全店铺生效 + 保留手动改名');
  // 制造「词库已更新、页面还是旧值」的场景：把自动名与当前值一起置为过期值
  p16.product_name = '旧塑料袋'; p16._auto_name = '旧塑料袋';
  pk.product_name = '旧折叠桌';  pk._auto_name = '旧折叠桌';
  await sleep(20);
  check('过期值不算手动改名', vm.isNameManuallyEdited(p16) === false);
  const before = fetchLog.length;
  await vm.refreshNameMatching();
  await sleep(40);
  check('调用了 /api/dictionary/rematch', fetchLog.slice(before).some(u => u.includes('/rematch')));
  check('手动改名的 mj355 被保留', p355.product_name === '手动改的压泥器', p355.product_name);
  check('当前店铺 llc16 被更新', p16.product_name === '塑料袋', p16.product_name);
  check('【全店铺】另一店铺 k001 也被更新', pk.product_name === '折叠桌', pk.product_name);
  check('刷新后 _auto_name 基线同步', p16._auto_name === '塑料袋' && pk._auto_name === '折叠桌',
        `${p16._auto_name}/${pk._auto_name}`);
  check('提示含更新数与保留数', String(vm.toast).includes('更新 2 个') && String(vm.toast).includes('保留手动改名 1 个'),
        vm.toast);

  console.log('\n[5] 改回自动名 -> 徽标自动消失');
  p16.product_name = '别的名字';
  await sleep(20);
  check('llc16 变为手动状态', vm.isNameManuallyEdited(p16) === true);
  p16.product_name = p16._auto_name;
  await sleep(20);
  check('改回自动名后恢复非手动', vm.isNameManuallyEdited(p16) === false);

  console.log('\n[6] 未收录商品：回填兜底名并计数');
  const saved = REMATCH_TABLE['店铺D-JP||k001'];
  delete REMATCH_TABLE['店铺D-JP||k001'];   // 让服务端判定为「未收录」
  await vm.refreshNameMatching();
  await sleep(40);
  check('未收录回填兜底名', pk.product_name === '兜底名', pk.product_name);
  check('提示含「未收录」', String(vm.toast).includes('未收录'), vm.toast);
  REMATCH_TABLE['店铺D-JP||k001'] = saved;

  console.log('\n[7] 无表格时点刷新给出提示');
  vm.allShopsData = {};
  await vm.refreshNameMatching();
  await sleep(20);
  check('空数据时提示先加载商品', String(vm.toast).includes('请先加载商品数据'), vm.toast);

  console.log('\n[8] 逐行投放词切分（v2.21.1 回归）');
  check('单个词', JSON.stringify(vm.splitPcWords('ちゃぶ台')) === '["ちゃぶ台"]',
        JSON.stringify(vm.splitPcWords('ちゃぶ台')));
  check('逗号分隔多个词',
        JSON.stringify(vm.splitPcWords('ちゃぶ台,座卓')) === '["ちゃぶ台","座卓"]',
        JSON.stringify(vm.splitPcWords('ちゃぶ台,座卓')));
  check('空词返回空数组', vm.splitPcWords('').length === 0);

  console.log('\n[9] 默认活动名格式（v2.21.2）');
  const savedTpl = vm.pcNameTpl, savedTypes = vm.pcMatchTypes, savedPcName = vm.pcName;
  vm.pcNameTpl = '{父SKU}{品名}-{广告类型}-{匹配类型}{投放词}_{日期}';
  vm.pcMatchTypes = ['broad'];
  vm.pcName = '矮桌';
  const sampleName = vm.pcCampaignName(
    { parent_sku: 'hch574', product_name: '矮桌', shop_name: '测试店' }, 'ちゃぶ台');
  check('父SKU+品名-广告类型-匹配类型+投放词_日期',
        /^hch574矮桌-手动-广泛ちゃぶ台_\d{8}$/.test(sampleName), sampleName);
  check('广泛不是宽泛', !sampleName.includes('宽泛'), sampleName);
  vm.pcNameTpl = savedTpl; vm.pcMatchTypes = savedTypes; vm.pcName = savedPcName;

  console.log('\n[10] 失败原因翻译 + 投放词默认空（v2.21.3）');
  check('投放词默认空', vm.pcBulkKeyword === '', String(vm.pcBulkKeyword));
  check('Cookie 过期给出操作提示',
        String(vm.pcFriendlyReason('根响应 code=2001, msg=验证失败')).includes('重新导入 Cookie'));
  check('空商品给出同步提示',
        String(vm.pcFriendlyReason('广告组里没有商品（SKU / ASIN 为空）')).includes('本地库是否已同步'));
  check('店铺无权限提示 Cookie 不匹配',
        String(vm.pcFriendlyReason('您没有店铺访问权限，请联系管理员')).includes('Cookie 账号不含这家店'));
  check('未收录错误保留原文',
        vm.pcFriendlyReason('未知错误 XYZ') === '未知错误 XYZ');

  console.log('\n[11] 出单复制广告（v2.23）');
  const navTexts = [...window.document.querySelectorAll('button')].map(b => b.textContent.trim());
  check('主导航有「出单复制广告」', navTexts.some(t => t.includes('出单复制广告')));
  check('暴露 ac 状态与方法', typeof vm.loadAdCopy === 'function' && typeof vm.createAdCopies === 'function');
  vm.acPreset(30);
  const today = new Date();
  const ymdLocal = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  const thirtyStart = new Date(); thirtyStart.setDate(thirtyStart.getDate() - 29);
  check('30天快捷区间含今天', vm.acEnd === ymdLocal(today) && vm.acStart === ymdLocal(thirtyStart),
        `${vm.acStart} ~ ${vm.acEnd}`);

  vm.acShopId = 's1';
  await vm.loadAdCopy();
  await sleep(30);
  check('预览接口拉到出单父体', vm.acRows.length === 1 && vm.acRows[0].parent_sku === 'rs175');
  check('预览带回本地快照信息', vm.acSync.source === 'local' &&
        vm.acSync.synced_at === '2026-12-03 09:00:00' && vm.acSync.fresh === true,
        JSON.stringify(vm.acSync));
  check('页面提示这是本地快照',
        String(window.document.body.textContent).includes('本地快照') &&
        String(window.document.body.textContent).includes('上次同步'));
  check('默认只看优先放量等级', vm.acTier === 'low' && vm.acFilteredRows.length === 1);
  vm.acTier = 'high';
  check('切到不建议等级后列表为空', vm.acFilteredRows.length === 0);
  vm.acTier = 'all';
  check('全部等级能看到该父体', vm.acFilteredRows.length === 1);
  vm.acTier = 'low';
  check('父体带广告条数分级与表现',
        vm.acRows[0].tier === 'low' && vm.acRows[0].campaign_count === 1 &&
        vm.acRows[0].campaigns[0].performance.ad_cost === 900);
  check('优先等级徽标有配色', vm.acTierClass('low').includes('emerald'));
  check('广告默认不勾选', vm.acSelectedCampaigns.length === 0 && vm.acRows[0].campaigns[0].selected === false);
  vm.toggleAcParent(vm.acRows[0]);
  check('父体全选生效', vm.acSelectedCampaigns.length === 1 && vm.acAllSelected === true);
  vm.toggleAcAll();
  check('取消全选生效', vm.acSelectedCampaigns.length === 0 && vm.acAllSelected === false);

  vm.acRows[0].campaigns[0].selected = true;
  const created = vm.acApplyCopyResults([{
    success: true, campaign_id: '111',
    campaign_name: 'rs175矮桌-手动-广泛ちゃぶ台_复制1', source_name: 'rs175矮桌-手动-广泛ちゃぶ台',
  }]);
  check('复制成功即时生成前端提示', created.length === 1 && vm.acRecentCreations.length === 1,
        JSON.stringify(vm.acRecentCreations));
  check('原广告标记已复制并取消勾选',
        vm.acRows[0].campaigns[0].copied === true && vm.acRows[0].campaigns[0].selected === false);
  check('新广告即时插入且不可重复复制',
        vm.acRows[0].campaigns.length === 2 &&
        vm.acRows[0].campaigns[1].just_created === true &&
        vm.acSelectedCampaigns.length === 0);
  check('复制后自动展开对应父体', vm.acExpanded.rs175 === true);

  check('无权限错误给出切号建议',
        String(vm.acFriendlyReason('code=360000 您没有店铺访问权限')).includes('切换'));
  check('缺词错误说明口径',
        String(vm.acFriendlyReason('投放词无数据：所选范围内没有曝光')).includes('零曝光'));
  check('未知错误保留原文', vm.acFriendlyReason('X-Y-Z') === 'X-Y-Z');

  console.log('\n[12] 复制按钮不会卡在「复制中」');
  await vm.loadAdCopy();
  await sleep(30);
  vm.acRows[0].campaigns[0].selected = true;
  const originalConfirm = window.confirm;
  window.confirm = () => true;
  delayAdCopyPreview = true;  // 若还自动重拉，这里会明显变慢
  const previewCallsBefore = fetchLog.filter(u => u.endsWith('/api/ad-copy/preview')).length;
  const pending = vm.createAdCopies();
  await sleep(40);
  check('创建请求返回后按钮立即恢复', vm.acCopying === false);
  await pending;
  await sleep(280);
  check('复制后不再自动重拉订单/广告/报表',
        fetchLog.filter(u => u.endsWith('/api/ad-copy/preview')).length === previewCallsBefore);
  check('复制后同步状态切换为本地更新', vm.acSync.source === 'local_update' &&
        vm.acSync.pending_verify === 1, JSON.stringify(vm.acSync));
  check('仍可继续操作（按钮未锁死）', vm.acCopying === false);
  const refreshBtn = [...window.document.querySelectorAll('button')]
    .find(b => b.textContent.includes('同步赛狐状态'));
  check('提供手动同步入口', !!refreshBtn);
  const previewBefore = fetchBodies.filter(x => x.url.endsWith('/api/ad-copy/preview')).length;
  await vm.acRefreshStatus();
  const previewCalls = fetchBodies.filter(x => x.url.endsWith('/api/ad-copy/preview'));
  const lastPreviewBody = previewCalls.length > previewBefore
    ? JSON.parse(previewCalls[previewCalls.length - 1].body || '{}') : {};
  check('手动同步会跳过本地快照', lastPreviewBody.refresh === true, JSON.stringify(lastPreviewBody));
  window.confirm = originalConfirm;
  delayAdCopyPreview = false;

  console.log('\n[13] 出单复制广告：状态筛选 + 一键开自动广告（v2.24）');
  await vm.loadAdCopy();
  await sleep(30);
  // 模拟真实店铺：同一个父体下还有暂停、归档的广告
  vm.acRows[0].campaigns.push(
    { campaign_id: '888', name: 'rs175矮桌-手动-精准-暂停', state: 'paused',
      state_label: '已暂停', type_label: '手动', performance: {} },
    { campaign_id: '999', name: 'rs175矮桌-自动-归档', state: 'archived',
      state_label: '已归档', type_label: '自动', performance: {} },
  );
  check('广告状态默认只看已开启', vm.acState === 'enabled');
  check('暂停 / 归档广告被默认筛掉',
        vm.acStateRows[0].campaigns.length === 1 &&
        vm.acStateRows[0].campaigns[0].campaign_id === '111',
        JSON.stringify(vm.acStateRows[0].campaigns.map(c => c.state)));
  check('分级按当前状态的广告条数重算',
        vm.acStateRows[0].tier === 'low' && vm.acStateRows[0].view_count === 1,
        `${vm.acStateRows[0].tier}/${vm.acStateRows[0].view_count}`);
  check('父体仍显示全部广告的开停数量',
        vm.acStateRows[0].enabled_count === 1 && vm.acStateRows[0].paused_count === 1 &&
        vm.acStateRows[0].archived_count === 1);
  vm.acState = 'paused';
  check('只看暂停能看到暂停广告',
        vm.acStateRows[0].campaigns.length === 1 &&
        vm.acStateRows[0].campaigns[0].state === 'paused');
  check('只看暂停时按暂停条数分级',
        vm.acStateRows[0].tier === 'low' && vm.acStateRows[0].view_count === 1);
  vm.acState = 'archived';
  check('只看归档能看到归档广告',
        vm.acStateRows[0].campaigns[0].state === 'archived');
  vm.acState = 'all';
  check('全部状态能看到三条广告', vm.acStateRows[0].campaigns.length === 3);
  vm.acState = 'enabled';
  vm.toggleAcAll();
  check('全选只选当前可见的已开启广告', vm.acSelectedCampaigns.length === 1);
  vm.toggleAcAll();
  check('取消全选不影响被筛掉的广告', vm.acSelectedCampaigns.length === 0);

  check('父体卡片提供一键开自动广告入口',
        [...window.document.querySelectorAll('button')].some(b => b.textContent.includes('开自动广告')));
  vm.toggleAcAuto(vm.acFilteredRows[0]);
  const autoForm = vm.acAutoForm.rs175;
  check('自动广告表单按父体初始化',
        !!autoForm && autoForm.campaign_name.includes('rs175'), JSON.stringify(autoForm));
  check('默认复用自动广告模块参数',
        autoForm.daily_budget === 100 && autoForm.strategy === 'Dynamic bids - down only' &&
        autoForm.default_bid === 25 && autoForm.campaign_site === 'amazonAll',
        JSON.stringify(autoForm));
  check('默认只填默认竞价，4 组竞价跟随', autoForm.include_targeting === false);
  check('高级设置默认收起', !vm.acAutoAdvanced.rs175);
  autoForm.campaign_name = 'rs175矮桌-自动-测试';
  autoForm.daily_budget = 150;
  autoForm.strategy = 'Dynamic bids - down only';
  const beforeAuto = vm.acRows[0].campaigns.length;
  window.confirm = () => true;
  await vm.acCreateAuto(vm.acFilteredRows[0]);
  await sleep(30);
  check('一键开广告调用复用接口',
        fetchBodies.some(x => x.url.endsWith('/api/ad-copy/create-auto-ad') &&
          JSON.parse(x.body || '{}').parent_sku === 'rs175' &&
          JSON.parse(x.body || '{}').campaign_name === 'rs175矮桌-自动-测试'));
  check('创建成功后即时插入新广告',
        vm.acRows[0].campaigns.length === beforeAuto + 1 &&
        vm.acRows[0].campaigns.some(c => c.name === 'rs175矮桌-自动-测试' && c.just_created));
  check('创建按钮恢复可用', vm.acAutoBusy.rs175 === false);
  check('给出创建成功提示', String(vm.acAutoMsg.rs175 || '').includes('创建成功'));

  // 只有暂停广告的父体：启用视角下等于「未开广告」，正好适合一键开新广告
  vm.acState = 'enabled';
  vm.acRows.push({
    parent_sku: 'rs999', product_name: '只有暂停广告的商品', orders: 1, qty: 1,
    campaign_count: 1, enabled_count: 0, paused_count: 1, archived_count: 0,
    campaigns: [{ campaign_id: 'x1', name: 'rs999-暂停', state: 'paused',
                  state_label: '已暂停', performance: {} }],
  });
  const pausedOnly = vm.acStateRows.find(r => r.parent_sku === 'rs999');
  check('只有暂停广告的父体在启用视角下算未开',
        !!pausedOnly && pausedOnly.tier === 'none',
        JSON.stringify(pausedOnly && { tier: pausedOnly.tier, n: pausedOnly.campaigns.length }));

  // 批量创建：打开面板默认入队，取消勾选可移出
  vm.acRows.push({
    parent_sku: 'rs888', product_name: '批量测试商品', orders: 1, qty: 1,
    child_count: 2, campaign_count: 0, enabled_count: 0, paused_count: 0, archived_count: 0,
    campaigns: [],
  });
  const row888 = vm.acStateRows.find(r => r.parent_sku === 'rs888');
  vm.toggleAcAuto(row888);
  check('打开面板默认加入批量', vm.acAutoQueue.some(x => x.key === 'rs888'));
  await sleep(30);
  check('顶部出现批量开广告入口',
        [...window.document.querySelectorAll('button')].some(b => b.textContent.includes('批量开广告')));
  vm.toggleAcAutoQueue(row888);
  check('取消勾选移出批量', !vm.acAutoQueue.some(x => x.key === 'rs888'));
  vm.toggleAcAutoQueue(row888);
  check('重新勾选回到批量', vm.acAutoQueue.some(x => x.key === 'rs888'));

  const batchBefore = fetchBodies.filter(x => x.url.endsWith('/api/ad-copy/create-auto-ad')).length;
  window.confirm = () => true;
  await vm.acBatchCreateAuto();
  await sleep(50);
  const batchCalls = fetchBodies
    .filter(x => x.url.endsWith('/api/ad-copy/create-auto-ad'))
    .slice(batchBefore);
  check('批量创建逐个提交',
        batchCalls.length === 1 &&
        JSON.parse(batchCalls[0].body || '{}').parent_sku === 'rs888',
        JSON.stringify(batchCalls.map(x => JSON.parse(x.body || '{}').parent_sku)));
  check('批量成功后移出队列', vm.acAutoQueue.length === 0);
  check('批量结果给出汇总', String(vm.acAutoBatchMsg).includes('成功 1 条'),
        String(vm.acAutoBatchMsg));
  check('批量按钮恢复可用', vm.acAutoBatchBusy === false);
  window.confirm = originalConfirm;

  console.log('\n[14] 筛选变更自动清空勾选（自动 / 手动 / 分类 / 出单复制）');
  // 前面的用例清空过 allShopsData，这里重新载入商品数据
  await vm.onDrop({ dataTransfer: { files: [new window.File(['dummy'], 'real.xlsx')] } });
  await sleep(50);

  // 自动广告：搜索框、四个下拉全部走同一个 watcher
  const autoFilters = [
    ['skuSearchKeyword', 'zzz'],
    ['adFilter', 'enabled'],
    ['bizFilter', 'none'],
    ['salesFilter', 'sold'],
    ['salesDays', 365],
  ];
  for (const [key, value] of autoFilters) {
    vm.allShopsData['店铺C-JP'].products[0].selected = true;
    vm.allShopsData['店铺D-JP'].products[0].selected = true; // 其他店铺的隐藏勾选也要清
    await sleep(10);
    check(`自动广告改动前已有勾选（${key}）`, vm.selectedProducts.length === 1);
    vm[key] = value;
    await sleep(30);
    const allProducts = Object.values(vm.allShopsData).flatMap(d => d.products || []);
    check(`筛选 ${key} 后自动广告勾选归零`,
          allProducts.every(p => !p.selected) &&
          vm.selectedProducts.length === 0 && !vm.isAllFilteredSelected,
          `已选 ${vm.selectedProducts.length}`);
    vm[key] = key === 'skuSearchKeyword' ? '' : (key === 'salesDays' ? 90 : '');
    await sleep(20);
  }
  Object.values(vm.allShopsData).forEach(d => (d.products || []).forEach(p => { p.selected = true; }));
  await sleep(20);
  vm.onShopChange();
  await sleep(20);
  check('切换店铺后所有店铺的自动广告勾选归零',
        Object.values(vm.allShopsData).every(d => (d.products || []).every(p => !p.selected)));

  // 手动广告：搜索 / 维度切换 / 重新查询都清
  vm.mtRows.push({ selected: true, target_asin: true }, { selected: true, target_asin: false });
  await sleep(20);
  check('手动广告改动前已有勾选', vm.mtSelected.length === 2);
  vm.mtKeyword = '不存在的词';
  await sleep(30);
  check('搜索关键词后手动广告勾选归零',
        vm.mtSelected.length === 0 && !vm.mtAllSelected &&
        vm.mtRows.every(r => !r.selected && !r.target_asin));
  vm.mtKeyword = '';
  vm.mtRows.push({ selected: true, target_asin: true });
  await sleep(20);
  vm.mtDimension = 'asin';
  await sleep(30);
  check('切换数据维度后手动广告勾选归零', vm.mtSelected.length === 0);
  vm.mtDimension = 'keyword';
  await sleep(20);

  // 按标题检索：筛选框变动清勾选
  vm.pcRows.push({ selected: true }, { selected: true });
  await sleep(20);
  check('分类投放改动前已有勾选', vm.pcSelected.length === 2);
  vm.pcFilter = 'rs999';
  await sleep(30);
  check('筛选父SKU后分类投放勾选归零', vm.pcSelected.length === 0 && vm.pcRows.every(r => !r.selected),
        `pcSelected=${vm.pcSelected.length}`);
  vm.pcFilter = '';
  await sleep(20);

  // 出单复制广告：状态切换 / 快捷区间 / 重新拉取都要清，且批量队列归零
  const acRow = vm.acStateRows.find(r => r.parent_sku === 'rs888');
  const queueAc = () => {
    if (!vm.acAutoOpen.rs888) vm.toggleAcAuto(acRow);
    if (!vm.acAutoInQueue(acRow)) vm.toggleAcAutoQueue(acRow);
  };
  queueAc();
  vm.toggleAcExpand(vm.acStateRows.find(r => r.parent_sku === 'rs175'));
  vm.acRows.forEach(r => (r.campaigns || []).forEach(c => { c.selected = true; }));
  await sleep(30);
  const anyAcSelected = () => vm.acRows.some(r => (r.campaigns || []).some(c => c.selected));
  check('出单复制改动前已有勾选与队列',
        anyAcSelected() && vm.acAutoQueue.length > 0 && Object.keys(vm.acExpanded).length > 0,
        `勾选=${anyAcSelected()} 队列=${vm.acAutoQueue.length} 展开=${Object.keys(vm.acExpanded).length}`);
  vm.acState = 'paused';
  await sleep(30);
  check('切换广告状态后勾选 / 展开 / 批量队列全部归零',
        !anyAcSelected() && vm.acAutoQueue.length === 0 &&
        Object.keys(vm.acExpanded).length === 0 && Object.keys(vm.acAutoOpen).length === 0,
        `勾选=${anyAcSelected()} 队列=${vm.acAutoQueue.length}`);
  vm.acState = 'enabled';
  queueAc();
  await sleep(20);
  vm.acPreset(7);
  await sleep(30);
  check('快捷区间切换后批量开广告计数归零', vm.acAutoQueue.length === 0);
  queueAc();
  await sleep(20);
  await vm.acRefreshStatus();
  await sleep(30);
  check('重新拉取数据后批量开广告计数归零', vm.acAutoQueue.length === 0);

  console.log('\n[15] 产品总览：父体表 + 展开该父体的广告活动（v2.25）');
  // 直接指定店铺，绕过店铺列表接口（本用例只验表格与展开行逻辑）
  vm.boardShopId = '563248';
  vm.boardPreset = 'last30';
  await vm.loadBoard();
  await sleep(40);
  check('父体表按本地商品库出数', vm.boardRows.length === 3,
        `rows=${vm.boardRows.length}`);
  check('区间信息回填（复制 / 导出都要用）',
        !!vm.boardPeriod && vm.boardPeriod.start === '2026-11-10' && vm.boardPeriod.end === '2026-12-09',
        JSON.stringify(vm.boardPeriod));
  check('汇总条有值', !!vm.boardSummary && vm.boardSummary.total === 3);
  check('金额格式化不写多余小数', vm.money(1234) === '1,234' && vm.money(1234.5) === '1,234.5',
        `${vm.money(1234)} / ${vm.money(1234.5)}`);
  check('空值不显示成 0%', vm.pct(null) === '—' && vm.pct(0.375) === '37.5%');

  // 快捷筛选：每个标签的计数都基于全表，不受其它筛选影响
  const quick = {};
  vm.boardQuickList.forEach(x => { quick[x.key] = x.count; });
  check('快捷筛选计数正确（未读广告状态时先按花费粗分）',
        quick.all === 3 && quick.burn === 1 && quick.hot === 1 && quick.high_acos === 1 &&
        quick.burn_off === 0 && quick.burn_none === 0,
        JSON.stringify(quick));
  vm.boardApplyQuick('burn');
  await sleep(30);
  check('「零单有花费」只留烧钱不出单的父体',
        vm.boardFiltered.length === 1 && vm.boardFiltered[0].parent_sku === 'rs999');
  vm.boardApplyQuick('hot');
  await sleep(30);
  check('「出单 ≥ 2」按订单数筛', vm.boardFiltered.length === 1 &&
        vm.boardFiltered[0].parent_sku === 'rs175');
  vm.boardApplyQuick('all');
  await sleep(30);

  // 排序：默认按广告花费倒序，空值永远沉底
  check('默认按广告花费倒序',
        vm.boardFiltered.map(r => r.parent_sku).join(',') === 'rs888,rs175,rs999',
        vm.boardFiltered.map(r => r.parent_sku).join(','));
  vm.boardSortBy('profit');
  await sleep(20);
  check('按毛利倒序：赚得多的在前',
        vm.boardFiltered[0].parent_sku === 'rs888',
        vm.boardFiltered.map(r => r.parent_sku).join(','));
  // 赛狐没返回毛利的行（比如店铺没权限）永远沉底，不管正序倒序
  vm.boardRows.push({ parent_sku: 'rs000', qty: 1, orders: 1, ad_cost: 10,
                      sales: 0, profit: null, profit_base: null,
                      ad_state: null, ad_enabled: null, acos: null,
                      title: '无毛利行', status_label: '在售' });
  await sleep(30);
  check('算不出毛利的行排最后',
        vm.boardFiltered[vm.boardFiltered.length - 1].parent_sku === 'rs000',
        vm.boardFiltered.map(r => r.parent_sku).join(','));
  vm.boardSortBy('profit');
  await sleep(30);
  check('正序时无毛利的也还在最后',
        vm.boardFiltered[vm.boardFiltered.length - 1].parent_sku === 'rs000',
        vm.boardFiltered.map(r => r.parent_sku).join(','));
  vm.boardRows.pop();
  vm.boardSortBy('ad_cost');
  await sleep(20);

  // 全选只作用于当前筛选下可见的行
  vm.boardToggleAll();
  await sleep(20);
  check('全选覆盖全部可见父体', vm.boardSelected.length === 3 && vm.boardAllSelected);
  vm.boardToggleAll();
  await sleep(20);
  check('再点一次取消全选', vm.boardSelected.length === 0);

  // 展开行：点一下才拉这个父体的广告活动，拉过就缓存
  const row175 = vm.boardRows.find(r => r.parent_sku === 'rs175');
  const campCallsBefore = fetchBodies.filter(x => x.url.includes('/api/product-board/campaigns')).length;
  await vm.boardToggleExpand(row175);
  await sleep(40);
  check('展开后按需拉取该父体的活动',
        fetchBodies.filter(x => x.url.includes('/api/product-board/campaigns')).length === campCallsBefore + 1);
  const campUrl = fetchBodies.filter(x => x.url.includes('/api/product-board/campaigns')).pop().url;
  check('拉活动时带上店铺 / 父SKU / 区间',
        campUrl.includes('shop_id=563248') && campUrl.includes('parent_sku=rs175') &&
        campUrl.includes('start=2026-11-10') && campUrl.includes('end=2026-12-09'),
        campUrl);
  check('活动列表落到该父体下', (vm.boardCampaigns.rs175 || []).length === 3,
        `${(vm.boardCampaigns.rs175 || []).length} 条`);
  await vm.boardToggleExpand(row175);
  await sleep(20);
  await vm.boardToggleExpand(row175);
  await sleep(30);
  check('再次展开不重复请求',
        fetchBodies.filter(x => x.url.includes('/api/product-board/campaigns')).length === campCallsBefore + 1);

  // 服务端覆盖率有 10 分钟缓存：用户刚在赛狐后台暂停完，缓存还写着「在跑」。
  // 展开拿到的活动列表才是真相，要以它为准把这一行改过来。
  vm.boardRows.push({
    parent_sku: 'rs777', parent_asin: 'B0RS777DDD', msku: 'rs777', title: '缓存过期的品',
    qty: 0, orders: 0, ad_cost: 5000, sales: 0, profit: -5000, profit_base: -5000,
    profit_rate: null, ad_state: 'enabled', ad_enabled: true, ad_total: 2,
    auto_count: 2, manual_count: 0, other_count: 0, business_count: 0, campaigns: [],
    status_label: '在售', yday_cost: 0, today_cost: 0, acos: null,
  });
  await sleep(30);
  vm.boardApplyQuick('burn');
  await sleep(30);
  check('缓存说在跑时先算进「零单还在烧」',
        vm.boardFiltered.some(r => r.parent_sku === 'rs777'),
        vm.boardFiltered.map(r => r.parent_sku).join(','));
  await vm.boardToggleExpand(vm.boardRows.find(r => r.parent_sku === 'rs777'));
  await sleep(40);
  const healed = vm.boardRows.find(r => r.parent_sku === 'rs777');
  check('展开后发现活动全暂停，就地改成「已关」',
        healed.ad_state === 'paused' && healed.ad_total === 0 && healed.ad_enabled === false,
        `state=${healed.ad_state} total=${healed.ad_total}`);
  await sleep(30);
  check('改完之后立刻从「零单还在烧」里消失',
        !vm.boardFiltered.some(r => r.parent_sku === 'rs777'),
        vm.boardFiltered.map(r => r.parent_sku).join(','));
  check('改完之后出现在「零单·已关」里',
        (vm.boardApplyQuick('burn_off'), true) &&
        vm.boardFiltered.some(r => r.parent_sku === 'rs777'),
        vm.boardFiltered.map(r => r.parent_sku).join(','));
  vm.boardRows = vm.boardRows.filter(r => r.parent_sku !== 'rs777');
  vm.boardApplyQuick('all');
  await sleep(30);

  // 活动级勾选：父体全选只选「已开启」，暂停的不能一起被带上
  vm.boardToggleParentCampaigns('rs175');
  await sleep(20);
  check('父体全选只勾已开启的活动',
        vm.boardCampaignSelected.length === 2 &&
        vm.boardCampaignSelected.includes('111') && vm.boardCampaignSelected.includes('222') &&
        !vm.boardCampaignSelected.includes('333'),
        JSON.stringify(vm.boardCampaignSelected));
  check('父体全选状态可回读', vm.boardParentCampaignsAllSelected('rs175') === true);
  vm.boardToggleParentCampaigns('rs175');
  await sleep(20);
  check('再点一次取消该父体全部活动', vm.boardCampaignSelected.length === 0);
  vm.boardToggleCampaign({ campaign_id: '222' });
  await sleep(20);
  check('单条活动可单独勾选', vm.boardPickedCampaignIds().join(',') === '222');

  // 关键：勾了具体活动就按活动暂停，不再按父体兜底
  const originalConfirmBoard = window.confirm;
  window.confirm = () => true;
  let beforePause = fetchBodies.filter(x => x.url.endsWith('/api/product-board/pause-ads')).length;
  await vm.boardPauseAds();
  await sleep(40);
  let pauseBody = JSON.parse(
    fetchBodies.filter(x => x.url.endsWith('/api/product-board/pause-ads'))[beforePause].body || '{}');
  check('勾了活动就按 campaign_ids 暂停',
        Array.isArray(pauseBody.campaign_ids) && pauseBody.campaign_ids.join(',') === '222' &&
        !pauseBody.parent_skus,
        JSON.stringify(pauseBody));
  check('只暂停不归档（state=paused）', pauseBody.state === 'paused');
  check('暂停成功后给出结果提示', String(vm.boardMsg).includes('已暂停'), String(vm.boardMsg));

  // 没勾活动时才按父体兜底
  vm.boardToggleRow('rs175');
  vm.boardToggleRow('rs999');
  await sleep(20);
  beforePause = fetchBodies.filter(x => x.url.endsWith('/api/product-board/pause-ads')).length;
  await vm.boardPauseAds();
  await sleep(40);
  pauseBody = JSON.parse(
    fetchBodies.filter(x => x.url.endsWith('/api/product-board/pause-ads'))[beforePause].body || '{}');
  check('没勾活动时按 parent_skus 暂停',
        Array.isArray(pauseBody.parent_skus) && pauseBody.parent_skus.length === 2 &&
        !pauseBody.campaign_ids,
        JSON.stringify(pauseBody));

  // 展开行里的单条「暂停 / 复制」
  // 上一段暂停成功后整表重载，展开的活动列表已作废，这里重新展开
  await vm.boardToggleExpand(vm.boardRows.find(r => r.parent_sku === 'rs175'));
  await sleep(40);
  const c222 = vm.boardCampaigns.rs175.find(c => c.campaign_id === '222');
  beforePause = fetchBodies.filter(x => x.url.endsWith('/api/product-board/pause-ads')).length;
  await vm.boardPauseCampaign(c222);
  await sleep(30);
  const onePause = JSON.parse(
    fetchBodies.filter(x => x.url.endsWith('/api/product-board/pause-ads'))[beforePause].body || '{}');
  check('单条活动暂停只提交这一条',
        onePause.campaign_ids.length === 1 && onePause.campaign_ids[0] === '222',
        JSON.stringify(onePause.campaign_ids));
  check('暂停后本地状态就地改掉（不用整表刷新）',
        c222.state === 'paused' && c222.state_label === '已暂停');
  check('暂停后从勾选里摘掉', !vm.boardCampaignSelected.includes('222'));

  vm.boardToggleCampaign({ campaign_id: '111' });
  await sleep(20);
  const beforeCopy = fetchBodies.filter(x => x.url.endsWith('/api/product-board/copy-ads')).length;
  await vm.boardCopyAds();
  await sleep(40);
  const copyBody = JSON.parse(
    fetchBodies.filter(x => x.url.endsWith('/api/product-board/copy-ads'))[beforeCopy].body || '{}');
  check('复制按 campaign_ids 走',
        Array.isArray(copyBody.campaign_ids) && copyBody.campaign_ids[0] === '111',
        JSON.stringify(copyBody));
  check('复制带上当前区间（新活动按这段数据配预算）',
        copyBody.start_date === '2026-11-10' && copyBody.end_date === '2026-12-09',
        `${copyBody.start_date}~${copyBody.end_date}`);
  check('复制成功后提示条数', String(vm.boardMsg).includes('已创建'), String(vm.boardMsg));
  window.confirm = originalConfirmBoard;

  // 单件成本：保存后本地立刻重算毛利，不整表重载
  const rowsBeforeCost = fetchBodies.filter(x => x.url.includes('/api/product-board/rows')).length;
  const costTarget = vm.boardRows.find(r => r.parent_sku === 'rs888');
  await vm.boardSaveCost(costTarget, '450');
  await sleep(40);
  const costBody = JSON.parse(
    fetchBodies.filter(x => x.url.endsWith('/api/product-board/cost')).pop().body || '{}');
  check('成本按父体保存',
        costBody.parent_sku === 'rs888' && Number(costBody.unit_cost) === 450 &&
        String(costBody.shop_id) === '563248', JSON.stringify(costBody));
  check('保存成本不触发整表重载',
        fetchBodies.filter(x => x.url.includes('/api/product-board/rows')).length === rowsBeforeCost);
  const r888c = vm.boardRows.find(r => r.parent_sku === 'rs888');
  check('本地在赛狐毛利上扣掉采购成本',
        r888c.has_cost === true && r888c.unit_cost === 450 &&
        r888c.profit === 5000 - 450 * 2 && r888c.profit_source === 'manual',
        `profit=${r888c.profit} src=${r888c.profit_source}`);

  // 筛选条件一变就清勾选（含活动级）
  vm.boardToggleRow('rs175');
  vm.boardToggleCampaign({ campaign_id: '111' });
  await sleep(20);
  check('改动前父体与活动都有勾选',
        vm.boardSelected.length === 1 && vm.boardCampaignSelected.length === 1);
  vm.boardKeyword = '矮桌';
  await sleep(40);
  check('搜索关键词后父体与活动勾选同时归零',
        vm.boardSelected.length === 0 && vm.boardCampaignSelected.length === 0);
  vm.boardKeyword = '';
  vm.boardToggleRow('rs888');
  await sleep(20);
  vm.boardStatus = 'stop';
  await sleep(40);
  check('切换状态筛选后勾选归零', vm.boardSelected.length === 0);
  vm.boardStatus = '';
  vm.boardToggleRow('rs888');
  await sleep(20);
  vm.boardAdFilter = 'on';
  await sleep(40);
  check('切换广告筛选后勾选归零', vm.boardSelected.length === 0);
  vm.boardAdFilter = '';
  await sleep(20);

  // 切区间 / 切店铺也要清（watch 覆盖不到这些入口，靠函数显式调用）
  vm.boardToggleRow('rs175');
  vm.boardToggleCampaign({ campaign_id: '111' });
  await sleep(20);
  vm.boardSetPreset('last7');
  await sleep(40);
  check('切换快捷区间后勾选 / 展开 / 活动列表全部重置',
        vm.boardSelected.length === 0 && vm.boardCampaignSelected.length === 0 &&
        Object.keys(vm.boardExpanded).length === 0 &&
        Object.keys(vm.boardCampaigns).length === 0,
        `勾选=${vm.boardSelected.length} 展开=${Object.keys(vm.boardExpanded).length}`);

  vm.boardToggleRow('rs175');
  await sleep(20);
  vm.boardShopId = '563249';
  vm.onBoardShopChange();
  await sleep(40);
  check('切换店铺后勾选与广告状态标记归零',
        vm.boardSelected.length === 0 && vm.boardCoverageLoaded === false);

  // 广告状态是单独一路：慢，不能跟主表绑在一起
  vm.boardShopId = '563248';
  await vm.loadBoard();
  await sleep(40);
  const idleBefore = vm.boardQuickList.find(x => x.key === 'idle_ad').count;
  check('未读广告状态时「有单未开广告」不算出来', idleBefore === 0, `idle_ad=${idleBefore}`);
  await vm.loadBoardCoverage();
  await sleep(40);
  check('读取广告状态后回填开启标记',
        vm.boardCoverageLoaded === true &&
        vm.boardRows.find(r => r.parent_sku === 'rs175').ad_enabled === true &&
        vm.boardRows.find(r => r.parent_sku === 'rs888').ad_enabled === false);
  check('读取广告状态后「有单未开广告」有数',
        vm.boardQuickList.find(x => x.key === 'idle_ad').count === 1);
  check('读取广告状态不重拉主表行数',
        vm.boardRows.length === 3);
  // 开启花费：只算还开着的活动；已暂停 / 从没开过的显示 0
  check('主表带回「开启花费」',
        vm.boardRows.find(r => r.parent_sku === 'rs175').ad_cost_on === 900 &&
        vm.boardRows.find(r => r.parent_sku === 'rs999').ad_cost_on === 0,
        `${vm.boardRows.find(r => r.parent_sku === 'rs175').ad_cost_on}/` +
        `${vm.boardRows.find(r => r.parent_sku === 'rs999').ad_cost_on}`);

  // 零单有花费要分「还在烧」和「已经关掉了」：关掉的不用再操作
  check('读状态后：已暂停的不再算「零单还在烧」',
        vm.boardQuickList.find(x => x.key === 'burn').count === 0 &&
        vm.boardQuickList.find(x => x.key === 'burn_off').count === 1,
        JSON.stringify(vm.boardQuickList.map(x => [x.key, x.count])));
  check('从未开过广告的单独一类',
        vm.boardQuickList.find(x => x.key === 'burn_none').count === 0,
        JSON.stringify(vm.boardQuickList.map(x => [x.key, x.count])));
  check('有销量但广告没在跑的能单独筛出来',
        vm.boardQuickList.find(x => x.key === 'idle_ad').count === 1,
        JSON.stringify(vm.boardQuickList.map(x => [x.key, x.count])));
  vm.boardApplyQuick('burn');
  await sleep(30);
  check('广告已全关的不再出现在「零单还在烧」里',
        vm.boardFiltered.length === 0,
        vm.boardFiltered.map(r => r.parent_sku).join(','));
  vm.boardApplyQuick('burn_off');
  await sleep(30);
  check('已关掉的单独归到「零单·已关」',
        vm.boardFiltered.length === 1 && vm.boardFiltered[0].parent_sku === 'rs999',
        vm.boardFiltered.map(r => r.parent_sku).join(','));
  vm.boardApplyQuick('idle_ad');
  await sleep(30);
  check('「有单未开广告」只留真有销量的',
        vm.boardFiltered.length === 1 && vm.boardFiltered[0].parent_sku === 'rs888',
        vm.boardFiltered.map(r => r.parent_sku).join(','));
  vm.boardApplyQuick('all');
  await sleep(30);

  // 毛利：赛狐给了就直接显示，不需要用户填成本
  const p175 = vm.boardRows.find(r => r.parent_sku === 'rs175');
  check('没填成本也显示毛利（赛狐口径）',
        p175.profit === 3100 && p175.has_cost === false,
        `profit=${p175.profit} has_cost=${p175.has_cost}`);
  check('毛利列不再默认弹出输入框',
        [...window.document.querySelectorAll('input')].filter(i => i.placeholder === '单件成本').length === 0,
        String([...window.document.querySelectorAll('input')].filter(i => i.placeholder === '单件成本').length));
  check('也不再出现「填成本」占位符',
        [...window.document.querySelectorAll('input')].filter(i => i.placeholder === '填成本').length === 0);
  vm.boardCostEdit.rs175 = true;
  await sleep(30);
  check('点「成本」才展开单件成本输入框',
        [...window.document.querySelectorAll('input')].some(i => i.placeholder === '单件成本'));
  vm.boardCostEdit.rs175 = false;
  await sleep(20);

  // 广告活动条数列：总数 + 自动 / 手动拆分，可按条数排序
  const r175 = vm.boardRows.find(r => r.parent_sku === 'rs175');
  const r888 = vm.boardRows.find(r => r.parent_sku === 'rs888');
  check('父体带出已开启活动总数', r175.ad_total === 2 && r888.ad_total === 0,
        `${r175.ad_total}/${r888.ad_total}`);
  check('自动 / 手动分开计数', r175.auto_count === 1 && r175.manual_count === 1);
  check('企业购单独标记，不混进总数',
        r175.business_count === 1 && r175.ad_total === 2,
        `business=${r175.business_count} total=${r175.ad_total}`);
  check('表头有「广告活动」列', vm.boardColumns.some(c => c.key === 'ad_total' && c.label === '广告活动'),
        JSON.stringify(vm.boardColumns.map(c => c.label)));
  check('表头有「开启花费」列，紧跟毛利',
        vm.boardColumns.findIndex(c => c.key === 'ad_cost_on') ===
        vm.boardColumns.findIndex(c => c.key === 'profit') + 1,
        JSON.stringify(vm.boardColumns.map(c => c.key)));
  check('「开启花费」可排序（点了会切排序键）',
        (() => { vm.boardSortBy('ad_cost_on'); return vm.boardSortKey === 'ad_cost_on'; })(),
        vm.boardSortKey);
  await sleep(20);
  vm.boardSortBy('ad_cost');
  check('该列可排序（点了会切排序键）',
        (() => { vm.boardSortBy('ad_total'); return vm.boardSortKey === 'ad_total'; })(),
        vm.boardSortKey);
  await sleep(30);
  check('按活动条数倒序：有广告的排前面',
        vm.boardFiltered[0].parent_sku === 'rs175',
        vm.boardFiltered.map(r => r.parent_sku).join(','));
  vm.boardSortBy('ad_total');
  await sleep(30);
  check('再点一次改成正序：0 条的排前面',
        vm.boardFiltered[0].parent_sku !== 'rs175',
        vm.boardFiltered.map(r => r.parent_sku).join(','));
  // 展开一行再看子表表头，否则子表根本没渲染，断言会假通过
  await vm.boardToggleExpand(vm.boardRows.find(r => r.parent_sku === 'rs175'));
  await sleep(40);
  const subHeads = [...window.document.querySelectorAll("table tbody tr td[colspan] table th")]
    .map(t => t.textContent.trim());
  check('展开行已渲染出子表', subHeads.length >= 8, JSON.stringify(subHeads));
  check('展开行不再有 ACOS 列', !subHeads.includes('ACOS'), JSON.stringify(subHeads));
  check('展开行保留花费 / 广告单 / 销售额',
        subHeads.includes('花费') && subHeads.includes('广告单') && subHeads.includes('销售额'),
        JSON.stringify(subHeads));

  // ------------------------------------------------ [16] 列宽 / 品名 / 词库建议
  console.log('\n[16] 列宽拖动 / 活动名品名 / 词库建议');

  // ---- 品名：活动名优先，没有就退回商品库标题 ----
  check('没活动名时品名用商品库标题',
        vm.boardTitleOf({ title: '矮桌（机翻）' }) === '矮桌（机翻）',
        vm.boardTitleOf({ title: '矮桌（机翻）' }));
  check('有活动名时用品名替换标题',
        vm.boardTitleOf({ title: '矮桌（机翻）', campaign_title: '窗子' }) === '窗子',
        vm.boardTitleOf({ title: '矮桌（机翻）', campaign_title: '窗子' }));
  check('活动名为空串时退回标题',
        vm.boardTitleOf({ title: '矮桌', campaign_title: '' }) === '矮桌');
  const tip = vm.boardTitleTip({ title: '矮桌（机翻）', campaign_title: '窗子', raw_title: 'FryWare 窓' });
  check('tooltip 同时给出活动名 / 商品库名 / 日文原名',
        tip.includes('窗子') && tip.includes('矮桌（机翻）') && tip.includes('FryWare 窓'), tip);

  // ---- 列宽：默认值 / 总宽 / 拖动 / 双击恢复 ----
  check('列宽有默认值', vm.boardColWidth('title') === 260, String(vm.boardColWidth('title')));
  const sumW = vm.boardColList.reduce((s, c) => s + vm.boardColWidth(c.key), 0);
  check('表格总宽 = 各列之和', vm.boardTableWidth === sumW, `${vm.boardTableWidth}/${sumW}`);
  check('列定义数量与表体一致（15 列）', vm.boardColList.length === 15,
        String(vm.boardColList.length));
  check('表头最后一列是操作', vm.boardColList[vm.boardColList.length - 1].key === '_action');
  check('表格里真的渲染出「开启花费」表头',
        [...window.document.querySelectorAll('thead th')]
          .some(t => t.textContent.includes('开启花费')),
        [...window.document.querySelectorAll('thead th')].map(t => t.textContent.trim()).join('|'));

  const titleTh = [...window.document.querySelectorAll('thead th')]
    .find(t => t.textContent.includes('品名'));
  const resizer = titleTh && titleTh.querySelector('.board-col-resizer');
  check('表头渲染出拖拽手柄', !!resizer);

  const w0 = vm.boardColWidth('title');
  resizer.dispatchEvent(new window.MouseEvent('mousedown', { clientX: 500, bubbles: true }));
  window.dispatchEvent(new window.MouseEvent('mousemove', { clientX: 560, bubbles: true }));
  await sleep(20);
  check('向右拖 60px 后列宽 +60', vm.boardColWidth('title') === w0 + 60,
        `${w0} -> ${vm.boardColWidth('title')}`);
  window.dispatchEvent(new window.MouseEvent('mouseup', { bubbles: true }));
  await sleep(20);
  const savedWidths = JSON.parse(window.localStorage.getItem('boardColWidths') || '{}');
  check('拖完写进 localStorage（下次打开还是这个宽度）', savedWidths.title === w0 + 60,
        JSON.stringify(savedWidths));

  // 边界：拖得再狠也不许把列拖没
  resizer.dispatchEvent(new window.MouseEvent('mousedown', { clientX: 500, bubbles: true }));
  window.dispatchEvent(new window.MouseEvent('mousemove', { clientX: -9999, bubbles: true }));
  await sleep(20);
  check('列宽有下限（不会被拖成 0）', vm.boardColWidth('title') === 44,
        String(vm.boardColWidth('title')));
  window.dispatchEvent(new window.MouseEvent('mouseup', { bubbles: true }));

  vm.boardResetColWidth('title');
  await sleep(10);
  check('双击恢复默认列宽', vm.boardColWidth('title') === 260,
        String(vm.boardColWidth('title')));

  vm.boardColWidths = { ...vm.boardColWidths, title: 400, sales: 200 };
  vm.boardResetColWidths();
  await sleep(10);
  check('「恢复默认列宽」把全部列都复原',
        vm.boardColWidth('title') === 260 && vm.boardColWidth('sales') === 96,
        `${vm.boardColWidth('title')}/${vm.boardColWidth('sales')}`);

  // ---- 词库建议：扫出缺词 / 疑似错词，导入后从列表移除 ----
  vm.dictPanel = false;
  await vm.loadDictSuggest();
  await sleep(30);
  check('词库建议面板打开', vm.dictPanel === true);
  check('扫出 2 条建议（缺词 + 疑似错词）', vm.dictRows.length === 2,
        String(vm.dictRows.length));
  check('缺词默认勾选', vm.dictRows[0].kind === 'missing' && vm.dictRows[0].selected === true);
  check('疑似错词默认不勾（要人工确认）', vm.dictRows[1].selected === false);
  check('勾选计数只算填了日文词和中文名的',
        vm.dictSelectedCount === 1, String(vm.dictSelectedCount));
  vm.dictSelectKind('missing');
  check('「只勾缺词」只勾缺词', vm.dictSelectedCount === 1);
  vm.dictToggleAll(true);
  check('全选按钮勾上全部', vm.dictSelectedCount === 2, String(vm.dictSelectedCount));

  const applyBefore = fetchBodies.filter(x => x.url.includes('/api/dictionary/suggest/apply')).length;
  await vm.applyDictSuggest();
  await sleep(40);
  const applyBody = JSON.parse(
    fetchBodies.filter(x => x.url.includes('/api/dictionary/suggest/apply')).pop().body || '{}');
  check('导入接口被调用一次',
        fetchBodies.filter(x => x.url.includes('/api/dictionary/suggest/apply')).length
        === applyBefore + 1);
  check('导入的日文词 / 中文名正确',
        applyBody.entries.length === 2 &&
        applyBody.entries.some(e => e.ja === 'ドラゴンボール' && e.zh === '龙珠'),
        JSON.stringify(applyBody.entries));
  check('导入时顺手刷新商品库品名', applyBody.refresh_names === true);
  check('导入成功后从建议列表移除', vm.dictRows.length === 0, String(vm.dictRows.length));
  check('导入成功有提示',
        vm.dictMsg.includes('已导入 2 条词') && vm.dictMsgOk === true, vm.dictMsg);

  // ---- 自动同步广告状态：只同步当前店铺，且一个会话只自动跑一次 ----
  check('测试环境默认关掉自动同步', vm.boardAutoSync === false);
  vm.boardCoverageLoaded = false;
  vm.boardCovLoading = false;
  const covCallsBefore = fetchBodies.filter(x => x.url.includes('coverage=1')).length;
  vm.boardAutoSync = true;             // 打开开关 -> 立刻补一次
  await sleep(120);
  check('打开自动同步后立刻同步当前店铺',
        fetchBodies.filter(x => x.url.includes('coverage=1')).length === covCallsBefore + 1,
        String(fetchBodies.filter(x => x.url.includes('coverage=1')).length - covCallsBefore));
  check('自动同步完把广告状态标记为已加载', vm.boardCoverageLoaded === true);

  vm.boardCoverageLoaded = false;
  const covCalls2 = fetchBodies.filter(x => x.url.includes('coverage=1')).length;
  await vm.maybeAutoSyncCoverage();
  await sleep(60);
  check('同一个店铺同一个会话不重复自动同步',
        fetchBodies.filter(x => x.url.includes('coverage=1')).length === covCalls2,
        String(fetchBodies.filter(x => x.url.includes('coverage=1')).length - covCalls2));

  // 换店铺 -> 新店铺才同步（请求里的 shop_id 必须是新店铺，不会顺带拉别的店铺）
  vm.boardCoverageLoaded = false;
  vm.boardShopId = '888888';
  const covCalls3 = fetchBodies.filter(x => x.url.includes('coverage=1')).length;
  await vm.maybeAutoSyncCoverage();
  await sleep(120);
  const covUrl = fetchBodies.filter(x => x.url.includes('coverage=1')).pop().url;
  check('换店铺只同步新选中的那个店铺',
        fetchBodies.filter(x => x.url.includes('coverage=1')).length === covCalls3 + 1 &&
        covUrl.includes('shop_id=888888'),
        covUrl);

  // ------------------------------------ [17] 全店明细同步 / 取消单分类
  console.log('\n[17] 全店活动明细同步 / 本地展开 / 有取消单');

  // 进店铺时后台同步全店活动明细，只同步当前店铺
  vm.boardAutoSync = false;
  vm.boardShopId = '563248';
  vm.boardCampaignsAll = {};
  vm.boardCampaigns = {};
  vm.boardExpanded = {};
  const allBefore = fetchBodies.filter(x => x.url.includes('/api/product-board/campaigns-all')).length;
  await vm.maybeSyncBoardData();
  await sleep(60);
  const allCalls = fetchBodies.filter(x => x.url.includes('/api/product-board/campaigns-all'));
  const allUrl = (allCalls[allCalls.length - 1] || {}).url || '';
  check('进入店铺自动同步全店活动明细',
        allCalls.length === allBefore + 1 && allUrl.includes('shop_id=563248') &&
        !allUrl.includes('shop_id=888888'), allUrl);
  check('全店明细按父 SKU 分组存在本地',
        Object.keys(vm.boardCampaignsAll).length === 2 &&
        (vm.boardCampaignsAll.rs888 || []).length === 2,
        JSON.stringify(Object.keys(vm.boardCampaignsAll)));
  check('同步时间回填到工具栏',
        String(vm.boardDetailAt).includes('2026-12-09 10:30'), String(vm.boardDetailAt));

  // 展开行直接读本地明细，不再逐父体打接口
  const perRowBefore = fetchBodies.filter(x => x.url.includes('/api/product-board/campaigns?')).length;
  const localRow888 = vm.boardRows.find(r => r.parent_sku === 'rs888');
  await vm.boardToggleExpand(localRow888);
  await sleep(40);
  check('展开直接读本地明细，不逐行请求接口',
        fetchBodies.filter(x => x.url.includes('/api/product-board/campaigns?')).length === perRowBefore,
        `请求数 ${fetchBodies.filter(x => x.url.includes('/api/product-board/campaigns?')).length - perRowBefore}`);
  check('本地明细落到展开子表', (vm.boardCampaigns.rs888 || []).length === 2,
        `${(vm.boardCampaigns.rs888 || []).length} 条`);
  const healed888 = vm.boardRows.find(r => r.parent_sku === 'rs888');
  check('本地明细也顺手修正主表广告状态',
        healed888.ad_enabled === true && healed888.ad_total === 1 &&
        healed888.ad_state === 'enabled',
        `state=${healed888.ad_state} total=${healed888.ad_total}`);
  check('开启花费只算开着的那条（120），不含暂停的 500',
        healed888.ad_cost_on === 120, String(healed888.ad_cost_on));

  // 大杂烩活动（一条挂多个父体）花费没法按父体拆，不计入开启花费
  vm.boardHealRowFromCampaigns('rs888', [
    { campaign_id: '881', name: 'rs888_手动浮漂', state: 'enabled',
      shared: false, targeting_type: 'manual', ad_cost: 120 },
    { campaign_id: '883', name: 'zln大杂烩6', state: 'enabled',
      shared: true, parent_count: 43, targeting_type: 'auto', ad_cost: 999 },
  ]);
  check('大杂烩活动不计入开启花费',
        vm.boardRows.find(r => r.parent_sku === 'rs888').ad_cost_on === 120,
        String(vm.boardRows.find(r => r.parent_sku === 'rs888').ad_cost_on));

  const rr999 = vm.boardRows.find(r => r.parent_sku === 'rs999');
  rr999.ad_cost_on = null;
  vm.boardCampaignsAll = {
    ...vm.boardCampaignsAll,
    rs999: [
      { campaign_id: '991', state: 'enabled', shared: true, ad_cost: 888 },
      { campaign_id: '992', state: 'enabled', shared: false, ad_cost: 222 },
    ],
  };
  vm.boardApplyCampaignSpend();
  check('明细兜底补开启花费时也跳过共享活动',
        vm.boardRows.find(r => r.parent_sku === 'rs999').ad_cost_on === 222,
        String(vm.boardRows.find(r => r.parent_sku === 'rs999').ad_cost_on));

  // 出过单但取消：有效销量仍是 0，但不能再混进「零单还在烧」
  const base175 = vm.boardRows.find(r => r.parent_sku === 'rs175');
  vm.boardRows.push({
    ...base175, parent_sku: 'rsCancel', parent_asin: 'B0CANCEL', title: '10月底出过单后来取消',
    qty: 0, orders: 1, cancelled: 1, ad_cost: 999, sales: 0, ad_sales: 0,
    profit: null, profit_base: null, profit_rate: null,
    ad_state: 'enabled', ad_enabled: true, ad_total: 1, auto_count: 0, manual_count: 1,
    other_count: 0, business_count: 0, campaigns: [], campaign_title: '手动浮漂',
  });
  await sleep(30);
  const qCancel = {};
  vm.boardQuickList.forEach(x => { qCancel[x.key] = x.count; });
  check('有取消单单独成一类', qCancel.cancel === 1, JSON.stringify(qCancel));
  check('出过单又取消的不算「零单还在烧」', qCancel.burn === 0,
        JSON.stringify(qCancel));
  check('快捷筛选按钮里有「有取消单」',
        [...window.document.querySelectorAll('button')].some(b => b.textContent.includes('有取消单')));
  vm.boardApplyQuick('burn');
  await sleep(30);
  check('「零单还在烧」里看不到这个取消单',
        !vm.boardFiltered.some(r => r.parent_sku === 'rsCancel'),
        vm.boardFiltered.map(r => r.parent_sku).join(','));
  vm.boardApplyQuick('cancel');
  await sleep(30);
  check('「有取消单」能单独筛出来',
        vm.boardFiltered.length === 1 && vm.boardFiltered[0].parent_sku === 'rsCancel',
        vm.boardFiltered.map(r => r.parent_sku).join(','));
  vm.boardRows = vm.boardRows.filter(r => r.parent_sku !== 'rsCancel');
  vm.boardApplyQuick('all');
  await sleep(20);

  console.log('\n' + '='.repeat(78));
  console.log(`结果：PASS ${OK}  FAIL ${FAIL}`);
  console.log('='.repeat(78));

  window.close();
  process.exit(FAIL ? 1 : 0);
})().catch(e => {
  console.error('测试异常：', e);
  process.exit(1);
});
