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
  beforeParse(win) { win.fetch = makeFetch(); },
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

  console.log('\n' + '='.repeat(78));
  console.log(`结果：PASS ${OK}  FAIL ${FAIL}`);
  console.log('='.repeat(78));

  window.close();
  process.exit(FAIL ? 1 : 0);
})().catch(e => {
  console.error('测试异常：', e);
  process.exit(1);
});
