#!/usr/bin/env bash
# 一键跑全部验收测试（v2.26）。
#   - test_1..3、test_5、test_8..19：纯 Python，直接运行
#   - test_4：需要后端已在 http://127.0.0.1:8000 运行
#   - test_6、test_20、test_30、test_31：需要 jsdom（受管 node 工作区）+ tests/_vendor/vue.global.prod.js
# v9 重点：test_2 的 [0] 段会把 BULK_COLUMNS 与 samples/AdvertisingBulksheetTemplate-seller.xlsx
#          的官方 31 列表头逐字比对，任何列名漂移都会被拦下。
set -u
cd "$(dirname "$0")/.."

# 默认用项目自带 venv（缺 numpy/apscheduler 的系统 python 会让 test_4/test_5 误报失败）
if [ -x "venv/Scripts/python.exe" ]; then
  _VENV_PY="venv/Scripts/python.exe"
elif [ -x ".venv/Scripts/python.exe" ]; then
  _VENV_PY=".venv/Scripts/python.exe"
else
  _VENV_PY="C:/Users/Administrator/.workbuddy-ai/binaries/python/envs/default/Scripts/python.exe"
fi
PY="${PY:-$_VENV_PY}"
# 受管 node 的版本目录会随环境升级（22.22 → 22.23 …），写死路径会突然失效；
# 优先用环境变量，其次自动取 versions 下最新的 node.exe。
if [ -z "${NODE:-}" ]; then
  NODE="$(ls -1d C:/Users/Administrator/.workbuddy-ai/binaries/node/versions/*/node.exe 2>/dev/null | tail -1)"
fi
NODE="${NODE:-C:/Users/Administrator/.workbuddy-ai/binaries/node/current/node.exe}"
NODE_MODULES="${NODE_MODULES:-C:/Users/Administrator/.workbuddy-ai/binaries/node/workspace/node_modules}"

total_pass=0
total_fail=0
failed_files=()

run_py () {
  local f="$1"
  local out
  out="$(PYTHONIOENCODING=utf-8 "$PY" "$f" 2>&1)"
  local line
  line="$(printf '%s\n' "$out" | grep -E '^结果：' | tail -1)"
  printf '%-46s %s\n' "$(basename "$f")" "${line:-未产出结果}"
  if [ -z "$line" ]; then
    printf '%s\n' "$out" | tail -12
    failed_files+=("$f")
    return
  fi
  local p fa
  p="$(printf '%s' "$line" | sed -E 's/.*PASS ([0-9]+).*/\1/')"
  fa="$(printf '%s' "$line" | sed -E 's/.*FAIL ([0-9]+).*/\1/')"
  total_pass=$((total_pass + p))
  total_fail=$((total_fail + fa))
  [ "$fa" != "0" ] && failed_files+=("$f")
  return 0
}

run_js () {
  local f="$1"
  local out line p fa
  out="$(NODE_PATH="$NODE_MODULES" "$NODE" "$f" 2>&1)"
  line="$(printf '%s\n' "$out" | grep -E '^结果：' | tail -1)"
  printf '%-46s %s\n' "$(basename "$f")" "${line:-未产出结果}"
  if [ -z "$line" ]; then
    printf '%s\n' "$out" | tail -12
    failed_files+=("$f")
    return
  fi
  p="$(printf '%s' "$line" | sed -E 's/.*PASS ([0-9]+).*/\1/')"
  fa="$(printf '%s' "$line" | sed -E 's/.*FAIL ([0-9]+).*/\1/')"
  total_pass=$((total_pass + p))
  total_fail=$((total_fail + fa))
  [ "$fa" != "0" ] && failed_files+=("$f")
  return 0
}

echo "==================================================================="
echo " Amazon Bulk Ads Generator · 全量验收测试 (v2.33.0)"
echo "==================================================================="

for f in tests/test_1_noun_matching.py tests/test_2_end_to_end.py \
         tests/test_3_dictionary_io.py tests/test_4_http_smoke.py \
         tests/test_5_v7_quantity_and_rematch.py tests/test_8_ad_coverage.py \
         tests/test_9_shop_daily.py tests/test_10_product_sales.py \
         tests/test_11_portfolio.py tests/test_12_campaign_site.py \
         tests/test_13_finance.py tests/test_14_finance_v2.py \
         tests/test_15_asin_fallback.py tests/test_16_product_category.py \
         tests/test_17_ad_copy.py tests/test_18_product_board.py \
         tests/test_19_portfolio_rename.py tests/test_21_cookie_keepalive.py \
         tests/test_22_multi_account_login.py tests/test_23_category_ads.py \
         tests/test_25_app_log.py tests/test_27_bid_history.py \
         tests/test_28_weekly_queue.py tests/test_29_toolbox.py; do
  run_py "$f"
done

if [ -d "$NODE_MODULES/jsdom" ] && [ -f tests/_vendor/vue.global.prod.js ]; then
  run_js tests/test_6_frontend_refresh.js
  run_js tests/test_20_rename_ui.js
  run_js tests/test_24_category_ads_ui.js
  run_js tests/test_26_logs_ui.js
  run_js tests/test_27_board_auto_ui.js
  run_js tests/test_30_toolbox_ui.js
  run_js tests/test_31_daily_chart_ui.js
else
  printf '%-46s %s\n' "test_6_frontend_refresh.js" "[SKIP] 缺少 jsdom 或 vue.global.prod.js"
  printf '%-46s %s\n' "test_20_rename_ui.js" "[SKIP] 缺少 jsdom 或 vue.global.prod.js"
  printf '%-46s %s\n' "test_24_category_ads_ui.js" "[SKIP] 缺少 jsdom 或 vue.global.prod.js"
  printf '%-46s %s\n' "test_26_logs_ui.js" "[SKIP] 缺少 jsdom 或 vue.global.prod.js"
  printf '%-46s %s\n' "test_27_board_auto_ui.js" "[SKIP] 缺少 jsdom 或 vue.global.prod.js"
  printf '%-46s %s\n' "test_30_toolbox_ui.js" "[SKIP] 缺少 jsdom 或 vue.global.prod.js"
  printf '%-46s %s\n' "test_31_daily_chart_ui.js" "[SKIP] 缺少 jsdom 或 vue.global.prod.js"
fi

echo "-------------------------------------------------------------------"
echo " 合计：PASS ${total_pass}   FAIL ${total_fail}"
if [ "${#failed_files[@]}" -gt 0 ]; then
  echo " 失败文件：${failed_files[*]}"
  exit 1
fi
echo " 全部通过"
