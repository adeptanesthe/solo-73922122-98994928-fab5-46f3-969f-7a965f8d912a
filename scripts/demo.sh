#!/usr/bin/env bash
# 演示脚本: 与 README 中 /docs 手动步骤一致, 用 curl 重放
#   签收(成本待核, 沿用转出方成本) -> 先卖(回执保留当时成本)
#   -> 漏报退回(不改账) -> 按原批次主键报齐成本(整单生效)
#   -> 同凭证重送返原结果 / 改值重报退回 -> 按回执号查结算成本。
# 用法: ./scripts/demo.sh [BASE_URL]   (默认 http://localhost:8000)
# 注意: 脚本面向全新数据卷(首次 docker compose up 的空卷), 与 README 步骤一一对应。
set -euo pipefail
BASE="${1:-http://localhost:8000}"

step() { printf '\n\033[1m== %s ==\033[0m\n' "$1"; }

# api METHOD PATH [JSON_BODY] : 打印 HTTP 状态码与(尽量美化的)响应体; 4xx/5xx 不中止脚本
api() {
  local method="$1" path="$2" body="${3:-}" tmp code
  tmp="$(mktemp)"
  if [ -n "$body" ]; then
    code=$(curl -s -o "$tmp" -w '%{http_code}' -X "$method" "$BASE$path" \
      -H 'Content-Type: application/json' -d "$body")
  else
    code=$(curl -s -o "$tmp" -w '%{http_code}' -X "$method" "$BASE$path")
  fi
  printf 'HTTP %s\n' "$code"
  python3 -m json.tool "$tmp" 2>/dev/null || cat "$tmp"
  rm -f "$tmp"
}

step "1. 合成买入批次开账: A 三批, B 一批(成本均为已核)"
api POST /accounts/A/lots '{"buy_date":"2024-01-05","batch_no":1,"qty":1000,"cost_cents":1050}'
api POST /accounts/A/lots '{"buy_date":"2024-01-05","batch_no":2,"qty":500,"cost_cents":1100}'
api POST /accounts/A/lots '{"buy_date":"2024-02-01","batch_no":1,"qty":800,"cost_cents":990}'
api POST /accounts/B/lots '{"buy_date":"2023-12-20","batch_no":1,"qty":300,"cost_cents":1500}'

step "2. 申请转仓 A->B 1200 股(按顺序冻结 原批次1=1000 + 原批次2=200)"
api POST /transfers '{"from_account":"A","to_account":"B","qty":1200}'

step "3. 在途卖出: A 卖 400(只扣未冻结的 原批次2 300@1100 + 原批次3 100@990)"
api POST /accounts/A/sells '{"qty":400}'

step "3b. 在途期间 B 卖 301 -> 409(只有自有 300, 在途 1200 不可卖)"
api POST /accounts/B/sells '{"qty":301}'

step "4. 签收 1100(凭证未到, 默认 cost_status=PENDING): 原批次1 实收1000、原批次2 实收100"
api POST /transfers/1/receipt '{"received_qty":1100}'

step "5. 重送同一签收 -> replay 原样返回; 实收数不一致的重送 -> 409"
api POST /transfers/1/receipt '{"received_qty":1100}'
api POST /transfers/1/receipt '{"received_qty":800}'

step "6. 先卖后核: B 卖 1350 -> 自有300@1500 + 到账批次(原1)1000@1050 + 到账批次(原2)50@1100"
#    卖出回执采用卖出入账当时的(沿用)成本, 合计 1,555,000 分
api POST /accounts/B/sells '{"qty":1350}'

step "7. 核前按回执号查结算成本(B 卖出回执=2): 有 2 个待核批次, 不给总成本"
api GET /accounts/B/sells/2/settlement
step "7b. A 的卖出回执=1 所用批次均已核 -> 直接给结算总成本 429,000 分"
api GET /accounts/A/sells/1/settlement

step "8. 漏报退回: 凭证只报原批次1(缺原批次2) -> 400, 列明 missing, 账目不变"
api POST /transfers/1/costs '{"costs":[{"lot_id":1,"cost_cents":1080}]}'
api GET /transfers/1/costs

step "9. 凭证报齐: 每条填原批次主键 + 整数分每股成本(原1=1080, 原2=1120) -> 整单生效"
api POST /transfers/1/costs '{"costs":[{"lot_id":1,"cost_cents":1080},{"lot_id":2,"cost_cents":1120}]}'

step "10. 同样凭证重送(换顺序/用到账批次主键) -> replay 返回原结果; 改值重报 -> 409 退回"
api POST /transfers/1/costs '{"costs":[{"lot_id":6,"cost_cents":1120},{"lot_id":5,"cost_cents":1080}]}'
api POST /transfers/1/costs '{"costs":[{"lot_id":1,"cost_cents":1099},{"lot_id":2,"cost_cents":1120}]}'

step "11. 补报后: B 剩余 50 股按核定成本 1120 列账(待核清零)"
api GET /accounts/B/position
step "11b. B 卖出回执=2 仍保留出单当时成本 1,555,000 分(不改写)"
api GET /accounts/B/sells/2
step "11c. 再查结算成本 -> 全部核定, 总成本 1,586,000 分(300@1500+1000@1080+50@1120)"
api GET /accounts/B/sells/2/settlement

step "12. 最终持仓(A 余 800 股可卖; B 余 50 股 @1120 已核)"
api GET /accounts/A/position
api GET /accounts/B/position

printf '\n\033[1m演示完成: 打开 %s/docs 可在 Swagger 中按同样顺序 Try it out。\033[0m\n' "$BASE"
