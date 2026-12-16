/**
 * v2.29 前端验收：运行日志与操作记录页面。
 *
 * 用真实 Vue 3 运行时在 jsdom 里跑 static/index.html，只打桩 fetch：
 *   1. 导航出现「运行日志」，切换后默认加载请求与登录态诊断
 *   2. 诊断卡片 / 登录态失效事件（含失效前请求量）/ 最近 ERP 接口调用
 *   3. 操作记录：列表渲染、筛选参数、失败提示、导出 CSV
 *   4. 运行日志文件：文件列表、尾部查看、级别/关键词过滤、下载链接
 *
 * 运行：node tests/test_26_logs_ui.js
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
let auditFail = false;

function json(obj, ok = true) {
  return { ok, status: ok ? 200 : 500, json: async () => obj };
}

const STATS = {
  ok: true, server_time: '2026-12-16 16:00:00',
  today_total: 12, last_10s: 1, last_1m: 3, last_5m: 8,
  current_inflight: 1, peak_inflight: 4, auth_fail_total: 1,
  per_minute: [{ minute: '15:59', count: 3 }],
  recent_auth_events: [{
    at: '2026-12-16 15:33:54', account_id: 'acc_x',
    endpoint: 'commonMultiShop/getCampaignList', code: 2001,
    message: '验证失败', last_10s: 2, last_60s: 15, peak_inflight: 4,
  }],
  recent_calls: [{
    at: '2026-12-16 15:59:10', account_id: 'acc_x',
    endpoint: 'product/pageList', method: 'POST', ok: true, code: 0,
    auth_fail: false, latency_ms: 120, inflight: 1, error: '',
  }],
};

const AUDIT_ROWS = [
  {
    id: 2, created_at: '2026-12-16 15:55:00', action: '创建类目广告', shop_id: '100001',
    account_id: 'acc_x', target: 'ff061/手動ロースター', result: 'ok',
    message: 'HTTP 200 · 88ms', elapsed_ms: 88, source: 'api',
  },
  {
    id: 1, created_at: '2026-12-16 15:50:00', action: '创建类目广告', shop_id: '100002',
    account_id: 'acc_y', target: 'zz999/ゴルフ', result: 'fail',
    message: 'HTTP 422 · 5ms', elapsed_ms: 5, source: 'api',
  },
];

const LOG_FILES = [
  { name: 'app-2026-12-16.log', size: 2048, size_kb: 2.0, updated_at: '2026-12-16 16:00:00' },
  { name: 'app-2026-12-15.log', size: 4096, size_kb: 4.0, updated_at: '2026-12-15 23:59:00' },
];

function makeFetch() {
  return async (url, opts) => {
    const u = String(url);
    const method = (opts && opts.method) || 'GET';
    calls.push({ url: u, method });
    if (u.startsWith('/api/logs/erp-stats')) return json(STATS);
    if (u.startsWith('/api/logs/audit')) {
      if (auditFail) return json({ ok: false, error: '审计表读取失败' });
      return json({ ok: true, rows: AUDIT_ROWS, count: AUDIT_ROWS.length });
    }
    if (u.startsWith('/api/logs/files')) return json({ ok: true, files: LOG_FILES });
    if (u.startsWith('/api/logs/tail')) {
      return json({
        ok: true, file: 'app-2026-12-16.log',
        lines: [
          '2026-12-16 15:33:54.120 [ERROR] [erp] 登录态失效 POST commonMultiShop/getCampaignList code=2001',
          '2026-12-16 15:59:10.000 [INFO] [erp] POST product/pageList account=acc_x ok code=0',
        ],
        total: 2, file_lines: 2,
      });
    }
    if (u.startsWith('/api/shops')) return json({ shops: [] });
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
  console.log('v2.29 前端验收：运行日志与操作记录');
  console.log('='.repeat(78));
  const vm = window.__vm;
  if (!vm) { console.log('  [FAIL] 未能获取 Vue 组件实例'); process.exit(1); }
  await sleep(150);
  const doc = window.document;

  console.log('\n[1] 入口与默认诊断视图');
  const navBtns = [...doc.querySelectorAll('nav button')].map(b => b.textContent.trim());
  check('导航里有「运行日志」', navBtns.some(t => t.includes('运行日志')), JSON.stringify(navBtns));
  calls.length = 0;
  await vm.switchTab('logs');
  await sleep(120);
  check('切到运行日志页', vm.activeTab === 'logs');
  check('默认视图是请求与登录态诊断', vm.lgView === 'diag');
  check('进页加载请求统计', calls.some(c => c.url.startsWith('/api/logs/erp-stats')));
  check('统计卡片数据已载入', vm.lgStats.today_total === 12 && vm.lgStats.peak_inflight === 4,
    JSON.stringify({ t: vm.lgStats.today_total, p: vm.lgStats.peak_inflight }));

  const page = doc.querySelector('#logs-page');
  check('页面渲染出来', !!page);
  const pageText = page.textContent;
  check('显示今日请求 / 近1分钟 / 并发峰值', pageText.includes('12') && pageText.includes('近 1 分钟请求') && pageText.includes('并发峰值'));
  check('页面提示如何判断请求过快', pageText.includes('请求过多过快'));
  const authTable = doc.querySelector('#lg-auth-table');
  check('登录态失效事件表渲染', !!authTable && authTable.textContent.includes('acc_x') && authTable.textContent.includes('2001'));
  check('失效事件带失效前 60 秒请求数与并发峰值',
    !!authTable && authTable.textContent.includes('15') && authTable.textContent.includes('4'));
  const callsTable = doc.querySelector('#lg-calls-table');
  check('最近 ERP 调用表渲染', !!callsTable && callsTable.textContent.includes('product/pageList')
    && callsTable.textContent.includes('120ms'));

  console.log('\n[2] 操作记录');
  calls.length = 0;
  await vm.lgSwitchView('audit');
  await sleep(100);
  check('切到操作记录视图', vm.lgView === 'audit');
  const auditCall = calls.find(c => c.url.startsWith('/api/logs/audit'));
  check('查询操作记录接口', !!auditCall && auditCall.url.includes('limit=200'), auditCall ? auditCall.url : '');
  check('操作记录已载入 2 条', vm.lgAuditRows.length === 2, String(vm.lgAuditRows.length));
  const auditTable = doc.querySelector('#lg-audit-table');
  check('操作记录表渲染动作与对象', !!auditTable && auditTable.textContent.includes('创建类目广告')
    && auditTable.textContent.includes('ff061/手動ロースター'));
  check('成功 / 失败状态区分', !!auditTable && auditTable.textContent.includes('成功') && auditTable.textContent.includes('失败'));

  calls.length = 0;
  vm.lgAuditShop = '100001';
  vm.lgAuditResult = 'fail';
  vm.lgAuditKeyword = '冲突';
  vm.lgAuditStart = '2026-12-01';
  vm.lgAuditEnd = '2026-12-16';
  await vm.lgLoadAudit();
  await sleep(60);
  const qUrl = (calls.find(c => c.url.startsWith('/api/logs/audit')) || {}).url || '';
  check('筛选条件拼进查询参数',
    qUrl.includes('shop_id=100001') && qUrl.includes('result=fail')
    && qUrl.includes('keyword=') && qUrl.includes('start=2026-12-01') && qUrl.includes('end=2026-12-16'),
    qUrl);

  auditFail = true;
  await vm.lgLoadAudit();
  await sleep(60);
  check('查询失败给出明确提示', String(vm.lgError || '').includes('审计表读取失败'), vm.lgError);
  check('查询失败清空旧数据（不显示过期结果）', vm.lgAuditRows.length === 0);
  auditFail = false;
  await vm.lgLoadAudit();
  await sleep(60);

  // 导出 CSV：有数据时触发下载不报错；无数据时给提示
  let blobCreated = false;
  const origCreate = window.URL.createObjectURL;
  window.URL.createObjectURL = () => { blobCreated = true; return 'blob:x'; };
  vm.lgExportAuditCsv();
  check('导出 CSV 触发下载', blobCreated === true);
  window.URL.createObjectURL = origCreate;
  vm.lgAuditRows = [];
  vm.lgExportAuditCsv();
  check('无数据导出时提示', String(vm.toast || '').includes('没有可导出'), vm.toast);

  console.log('\n[3] 运行日志文件');
  calls.length = 0;
  await vm.lgSwitchView('file');
  await sleep(120);
  check('切到运行日志文件视图', vm.lgView === 'file');
  check('读取日志文件列表', calls.some(c => c.url.startsWith('/api/logs/files')));
  check('默认选中最新文件并读取尾部', vm.lgFile === 'app-2026-12-16.log'
    && calls.some(c => c.url.startsWith('/api/logs/tail') && c.url.includes('app-2026-12-16.log')),
    vm.lgFile);
  check('日志尾部内容渲染', vm.lgTailLines.length === 2 && page.textContent.includes('登录态失效 POST commonMultiShop'));
  check('文件下拉含大小', page.textContent.includes('app-2026-12-15.log') && page.textContent.includes('4 KB'));
  const dl = [...page.querySelectorAll('a')].find(a => String(a.getAttribute('href')).includes('/api/logs/download'));
  check('提供下载链接', !!dl && dl.getAttribute('href').includes('file=app-2026-12-16.log'),
    dl ? dl.getAttribute('href') : 'no link');

  calls.length = 0;
  vm.lgTailLevel = 'ERROR';
  vm.lgTailKeyword = '2001';
  await vm.lgLoadTail();
  await sleep(60);
  const tUrl = (calls.find(c => c.url.startsWith('/api/logs/tail')) || {}).url || '';
  check('日志过滤参数拼进查询', tUrl.includes('level=ERROR') && tUrl.includes('keyword=2001'), tUrl);

  // 切回诊断视图刷新
  calls.length = 0;
  await vm.lgSwitchView('diag');
  await sleep(80);
  check('切回诊断视图重新拉统计', calls.some(c => c.url.startsWith('/api/logs/erp-stats')));

  console.log('='.repeat(78));
  console.log(`结果：PASS ${OK}  FAIL ${FAIL}`);
  console.log('='.repeat(78));
  process.exit(FAIL ? 1 : 0);
})();
