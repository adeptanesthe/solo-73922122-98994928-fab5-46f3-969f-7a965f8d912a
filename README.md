# 券商模拟盘 · 股票转仓 API(含成本凭证补报)

FastAPI 接单 + SQLite 存持仓。单标的(`SIMU`)、两账户(`A` → `B`)单向转仓,每次只挂一笔在途转仓。
支持「成本凭证未到也能签收」:实收批次先标**成本待核**并沿用转出方成本,可照常卖出;凭证到后按转仓单补报,报齐才整单生效。

## 规则

- **开账**:用合成买入批次(`POST /accounts/{account}/lots`),每批含买入日、批次号、股数、每股成本(整数分);合成批次成本视为已核(`cost_status=VERIFIED`)。
- **扣减顺序**(冻结/卖出/签收共用):买入日升序,同日按批次号升序,再按批次主键兜底。
- **申请转仓**(`POST /transfers`):按上述顺序冻结股份;已有在途单时拒绝(每次只挂一笔)。
- **在途期间**:转出方只能卖未冻结股份(顺序不变);转入方只能卖已到账股份(在途股份不在其账上)。
- **签收**(`POST /transfers/{id}/receipt`):按原冻结顺序转入实收股数,可为 0、最多为申请股数,余股解冻;到账批次保留原买入日、批次号。默认 `cost_status="PENDING"`:本单实收批次标为**成本待核**,`cost_cents` 先沿用转出方成本;也可在签收时传 `"cost_status":"VERIFIED"` 表示凭证已到、沿用成本直接核定。
- **成本补报**(`POST /transfers/{id}/costs`):凭证到后**按转仓单号**补报,请求体 `{"costs":[{"lot_id":<原批次主键>,"cost_cents":<整数分每股成本>}, ...]}`。
  - `lot_id` 取转仓单详情 `lines[].lot_id`(即**原批次主键** = 转出方批次主键;`qty_received>0` 的行才是实收批次)。也兼容填签收后到账批次的 `received_lot_id`。
  - **实收批次恰好报齐才整单生效**:必填清单不多、不少、不重;缺报(`missing_original_lot_ids`)、多报(`unknown_lot_ids`)、重复(`duplicate_lot_ids`)或报文非法一律 400/422,**事务回滚、失败不改账**。
  - 报齐后同一事务内把各到账批次改为核定成本并置 `VERIFIED`,转仓单 `cost_status=CONFIRMED`(整单生效),并留存凭证。
  - **同样的凭证重送**(条目顺序不同、或用到账批次主键、或别名键)返回首次核定的原结果,带 `"replay": true`;**核定生效后改值重报**返回 409(`COST_VOUCHER_CHANGED`),账目不变。
  - **补报成功后,剩余股份按核定成本列账**(到账批次行的 `cost_cents` 更新;已售罄批次仅用于结算口径)。
- **卖出回执成本快照**:`POST /accounts/{account}/sells` 的回执 `lots[].cost_cents` 取**卖出入账当时**批次上的成本(待核时即沿用成本),写入 `sell_lots` 快照;之后补报改价**不会**改写已出回执(`GET /accounts/{account}/sells/{id}` 原样返回)。
- **结算成本查询**(`GET /accounts/{account}/sells/{sell_id}/settlement`,另有别名 `GET /sells/{sell_id}/settlement`):按回执号检查所用批次的核定状态——全部 `VERIFIED` 才返回 `total_settlement_cost_cents`(按核定成本 × 回执用量);否则 `settlement_status="COST_PENDING"`、`total_settlement_cost_cents=null`,并在 `pending_batches` 列明待核批次。响应同时保留回执原口径 `receipt_total_cost_cents`。
- **失败与幂等**:签收校验失败(如实收 > 申请)时两边持仓与冻结照旧(事务回滚);同一转仓重复签收只入账一次,重送返回原结果。
- **旧 SQLite 卷续用**:启动时自动加列迁移(`lots.cost_status/cost_verified_at`、`transfers.cost_status/cost_confirmed_at`、`transfer_lots.received_lot_id`、新建 `transfer_cost_vouchers`);旧数据里的**原有成本一律视为已核**(旧批次 `VERIFIED`,旧已签收单 `CONFIRMED`),旧卖出回执可直接查结算成本。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

Compose 中 `DB_PATH=/data/simu.db`,挂在命名卷 `simu-data` 上;容器重建/升级后数据卷与旧库继续可用(首次启动自动迁移)。服务带 `/docs` 健康检查。

本地开发(不用 Docker):

```bash
pip install -r requirements-dev.txt
DB_PATH=./dev.db uvicorn app.main:app --reload   # http://localhost:8000/docs
python -m pytest tests/ -v                        # 9 个用例(含先卖后核/漏报退回/旧卷迁移)
./scripts/demo.sh                                 # 对运行中的服务重放完整演示(默认 :8000)
```

## 在 /docs 演示:签收待核 → 先卖 → 漏报退回 → 补报 → 结算

打开 `http://localhost:8000/docs`,依次 Try it out(`scripts/demo.sh` 与本流程一一对应,面向全新数据卷):

**1. 开账** — `POST /accounts/{account}/lots`

| account | buy_date | batch_no | qty | cost_cents |
|---|---|---|---|---|
| A | 2024-01-05 | 1 | 1000 | 1050 |
| A | 2024-01-05 | 2 | 500 | 1100 |
| A | 2024-02-01 | 1 | 800 | 990 |
| B | 2023-12-20 | 1 | 300 | 1500 |

**2. 申请转仓** — `POST /transfers`,body `{"from_account":"A","to_account":"B","qty":1200}`
→ 冻结原批次 `lot_id=1` 1000 + `lot_id=2` 200;`GET /accounts/A/position` 可见 `total_frozen=1200`。
此时再 `POST /transfers` 会 409(每次只挂一笔)。

**3. 在途卖出** — `POST /accounts/A/sells`,body `{"qty":400}`
→ 回执(sell_id=1):lot2 300 股 @1100 + lot3 100 股 @990,合计 429000 分。
`POST /accounts/B/sells` 卖 301 → 409(B 只有自有 300,在途不可卖)。

**4. 签收(凭证未到,成本待核)** — `POST /transfers/1/receipt`,body `{"received_qty":1100}`(默认 `cost_status=PENDING`)
→ 原批次 1 实收 1000(到账为 B 的 `received_lot_id=5`,沿用 1050,`cost_status=PENDING`);
原批次 2 实收 100(到账 `received_lot_id=6`,沿用 1100,`PENDING`);A 侧余股解冻。
再次同样签收 → 200 且 `replay: true`;改 `received_qty=800` 重送 → 409。

**5. 先卖后核** — `POST /accounts/B/sells`,body `{"qty":1350}`(sell_id=2)
→ 回执按顺序:B 自有 `2023-12-20/#1` 300 @1500、到账批次(原1)1000 @1050、到账批次(原2)50 @1100;
回执总成本 **1,555,000 分**(卖出当时的沿用成本,此后固定不变)。B 还剩原批次2 到账批次的 50 股。

**6. 核前查结算** — `GET /accounts/B/sells/2/settlement`
→ `settlement_status=COST_PENDING`、`total_settlement_cost_cents=null`,`pending_batches` 列出 lot_id 5、6 两个待核批次。
`GET /accounts/A/sells/1/settlement` → A 的回执所用批次均已核,直接 `SETTLED` / 429000 分。

**7. 漏报退回** — `POST /transfers/1/costs`,body 只报一条:
```json
{"costs":[{"lot_id":1,"cost_cents":1080}]}
```
→ **400** `COST_REPORT_NOT_EXACT`,`missing_original_lot_ids:[2]`;转仓单仍 `PENDING`,持仓与成本不变(`GET /transfers/1/costs` 可见应报清单 `[1,2]`、`voucher:null`)。

**8. 凭证报齐,整单生效** — `POST /transfers/1/costs`:
```json
{"costs":[{"lot_id":1,"cost_cents":1080},{"lot_id":2,"cost_cents":1120}]}
```
→ 200 `cost_status=CONFIRMED, effective=true`,`applied` 给出每条原批次主键、到账批次主键、沿用成本与核定成本。

**9. 重放与改值**
- 同凭证重送(换成 `[{"lot_id":6,"cost_cents":1120},{"lot_id":5,"cost_cents":1080}]`,即用到账批次主键且乱序)→ 200 `replay:true`,返回原结果。
- 改值 `[{"lot_id":1,"cost_cents":1099},{"lot_id":2,"cost_cents":1120}]` → **409** `COST_VOUCHER_CHANGED`,账目不变。

**10. 核后列账与结算**
- `GET /accounts/B/position`:只剩 50 股,`lot_id=6`、`cost_cents=1120`、`cost_status=VERIFIED`,`pending_cost_qty=0`(剩余股份按核定成本列账)。
- `GET /accounts/B/sells/2`:回执仍是 **1,555,000 分**(出单当时成本保留原样)。
- `GET /accounts/B/sells/2/settlement`:→ `SETTLED`,结算总成本 **1,586,000 分** = 300×1500 + 1000×1080 + 50×1120。

`scripts/demo.sh` 与上述步骤一一对应,可命令行重放:`./scripts/demo.sh http://localhost:8000`。

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/accounts/{account}/lots` | 合成买入批次开账(成本已核) |
| GET | `/accounts/{account}/position` | 持仓(含冻结/可用/`cost_status`/`pending_cost_qty`) |
| POST | `/accounts/{account}/sells` | 卖出,回执含所用批次与**出单当时**成本快照 |
| GET | `/accounts/{account}/sells` | 卖出回执列表 |
| GET | `/accounts/{account}/sells/{sell_id}` | 卖出回执详情(快照原样) |
| GET | `/accounts/{account}/sells/{sell_id}/settlement` | 按回执号查结算成本(全核定才给总成本,否则列待核批次) |
| GET | `/sells/{sell_id}/settlement` | 结算查询的不限账户别名 |
| POST | `/transfers` | 申请转仓(冻结) |
| GET | `/transfers`、`/transfers/{id}` | 转仓单查询(行内含原/到账批次主键与成本状态) |
| POST | `/transfers/{id}/receipt` | 签收(不足额入账、余股解冻、幂等;可标 `PENDING`/`VERIFIED`) |
| POST | `/transfers/{id}/costs` | 补报成本凭证(原批次主键;报齐生效;同凭证重放;改值 409) |
| GET | `/transfers/{id}/costs` | 成本核定状态、应报原批次清单与已存凭证 |

`/transfers/{id}/cost`、`/transfers/{id}/cost-report` 为补报接口的兼容别名;成本条目还接受 `original_lot_id`/`source_lot_id` 与 `cost`/`unit_cost_cents` 等键名,报文支持 `{"lines":...}`/`{"items":...}` 或裸列表。

账户、标的可用环境变量 `TRANSFER_FROM` / `TRANSFER_TO` / `SIMU_SYMBOL` / `DB_PATH` 调整。
