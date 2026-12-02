#!/usr/bin/env bash
# 与在 FastAPI /docs（Swagger UI）「linkage」标签上逐接口点击等价的纯 curl 演示。
#
# 前置：docker compose up -d --build（docker-compose.yml 已配置
#       DOME_SEED_LINKAGE_DEMO=true，首次启动自动载入 12 机环形 + 完工工单 + 实测 30）。
# 复现：bash scripts/linkage_curl.sh
#
# 剧情：备用控台(容量6)换用前核查 → 12 台环形接缝迫使 12 台同批（最少同步 12）
#       → 主控台(12)胜任、备用控台(6)不胜任；按核查号 LC-xxxx 查验；
#       随后新增一条接缝，旧号立即 409 LINKAGE_CHECK_STALE。
set -u
BASE="${BASE_URL:-http://127.0.0.1:8000}"
PY="${PYTHON:-python3}"

section() {
  echo
  echo "======================================================================"
  echo "$*"
  echo "======================================================================"
}

section "0. 健康检查"
curl -fsS "$BASE/api/health" && echo

section "1. 两种控台单次同步容量（GET /api/consoles）"
curl -sS "$BASE/api/consoles" | "$PY" -c "
import json,sys
d=json.load(sys.stdin)
print('回档上限:', d['restore_limit'])
for c in d['consoles']:
    print('  %-7s %s 容量=%s 台' % (c['console_id'], c['name'], c['capacity']))
"

section "2. 种子全场快照核对（12 机位 / 12 环缝 / 12 完工工单 / 12 实测读数）"
curl -sS "$BASE/api/state" | "$PY" -c "
import json,sys
d=json.load(sys.stdin)
print('projectors:', len(d['projectors']), 'seams:', len(d['seams']),
      'orders:', len(d['orders']), 'measurements:', len(d['measurements']), 'rev:', d['site_revision'])
print('实测档位:', sorted((m['machine_no'], m['level']) for m in d['measurements']))
print('工单档位:', sorted((o['machine_no'], o['dispatch_gear'], o['status']) for o in d['orders']))
"

section "3. 发起联动核查（POST /api/linkage-checks，空体即使用已提交现场配置）"
TMP_RESP="$(mktemp)"
CODE=$(curl -sS -o "$TMP_RESP" -w '%{http_code}' -X POST "$BASE/api/linkage-checks" \
  -H 'Content-Type: application/json' -d '{"note":"linkage_curl.sh"}')
echo "HTTP $CODE"
"$PY" -c "
import json
d=json.load(open('$TMP_RESP'))
c=d['check']; r=c['result']
print('核查号:', c['check_no'], ' 配置版本:', c['config_revision'], ' 状态:', r['status'])
print('需回档:', r['restore_count'], '台；最少单次同步:', r['minimum_sync_count'], '台')
print('强制同批组:', [(g['group_id'], g['machines'], g['size']) for g in r['mandatory_groups']])
for x in r['console_comparison']:
    print('  控台 %-7s 容量=%2s 最少需要=%2s → %s（%s）' % (x['console_id'], x['capacity'], x['required_sync_count'], x['verdict'], x['detail']))
print('决策:', r['decision']['summary'])
"
CHECK_NO="$("$PY" -c "import json; print(json.load(open('$TMP_RESP'))['check_no'])")"
echo "CHECK_NO=$CHECK_NO"
rm -f "$TMP_RESP"

section "4. 按号查验结果（GET /api/linkage-checks/$CHECK_NO）"
curl -sS -o /tmp/lc-get.json -w 'HTTP %{http_code}\n' "$BASE/api/linkage-checks/$CHECK_NO"
"$PY" -c "
import json
d=json.load(open('/tmp/lc-get.json'))
c=d['check']
print('number_valid =', c['number_valid'], '; check_no =', c['check_no'])
print('批次计划:')
for b in c['result']['batch_plan']:
    print('  批%s 组%s 机位=%s 批后合规=%s' % (b['batch'], b.get('group_id'), b['machines'], b['compliance']['ok']))
"
rm -f /tmp/lc-get.json

section "5. 现场新增一条接缝 → 旧号立即失效（GET 应 409 LINKAGE_CHECK_STALE）"
curl -sS -o /tmp/lc-add.json -w '新增接缝 HTTP %{http_code}\n' -X POST "$BASE/api/seams" \
  -H 'Content-Type: application/json' -d '{"a":1,"b":3,"dmin":-5,"dmax":5}'
"$PY" -m json.tool /tmp/lc-add.json | head -20
curl -sS -o /tmp/lc-stale.json -w '查验旧号 HTTP %{http_code}\n' "$BASE/api/linkage-checks/$CHECK_NO"
"$PY" -c "
import json
e=json.load(open('/tmp/lc-stale.json'))['error']
print('error.code =', e['code'])
print('message =', e['message'])
print('latest_change =', e['details'].get('latest_change'))
"
rm -f /tmp/lc-add.json /tmp/lc-stale.json

echo
echo "完成。浏览器打开 $BASE/docs → 「linkage」标签可交互式复现；"
echo "也可在 POST /api/linkage-checks 请求体用 capacity_overrides 对比任意控台容量，例如："
echo '  {"capacity_overrides": {"backup": 12}}'
