"""成本凭证补报/核定 新规则自测。

覆盖任务要求的关键路径:
- 先卖后核: 签收标成本待核(沿用转出方成本) -> 按原顺序卖出(回执保留当时成本)
  -> 漏报退回(不改账) -> 报齐整单生效 -> 剩余股份按核定成本列账;
- 同凭证重送返回原结果; 改值重报 409 退回;
- 按回执号查结算成本: 批次未全核定前列明待核批次, 全核定后给总成本;
- 旧 SQLite 卷续用, 原有成本视为已核。
"""
import os
import sqlite3
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.main import create_app  # noqa: E402


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "cost.db"))
    with TestClient(app) as c:
        yield c


def open_lot(client, account, buy_date, batch_no, qty, cost_cents):
    r = client.post(
        f"/accounts/{account}/lots",
        json={"buy_date": buy_date, "batch_no": batch_no, "qty": qty, "cost_cents": cost_cents},
    )
    assert r.status_code == 201, r.text
    return r.json()


def report_costs(client, transfer_id, costs):
    return client.post(f"/transfers/{transfer_id}/costs", json={"costs": costs})


def test_sell_first_then_verify_missing_report_rejected_and_settlement(client):
    """端到端: 签收(待核) -> 先卖 -> 漏报退回 -> 报齐生效 -> 剩余按核定价 -> 结算。"""
    # 开账: A 两批(将被转仓), B 自有一批
    open_lot(client, "A", "2024-01-05", 1, 1000, 1050)  # lot 1
    open_lot(client, "A", "2024-01-05", 2, 500, 1100)   # lot 2
    open_lot(client, "B", "2023-12-20", 1, 300, 1500)  # lot 3

    # 申请转仓 1200 -> 冻结原批次 1:1000 + 2:200
    r = client.post("/transfers", json={"from_account": "A", "to_account": "B", "qty": 1200})
    assert r.status_code == 201, r.text
    t = r.json()
    assert [(l["lot_id"], l["qty_frozen"]) for l in t["lines"]] == [(1, 1000), (2, 200)]

    # 签收 1100(默认成本待核): 原批次1 实收 1000, 原批次2 实收 100
    r = client.post("/transfers/1/receipt", json={"received_qty": 1100})
    assert r.status_code == 200, r.text
    t = r.json()
    assert t["status"] == "RECEIVED" and t["cost_status"] == "PENDING"
    assert [(l["lot_id"], l["qty_received"], l["cost_status"]) for l in t["lines"]] == [
        (1, 1000, "PENDING"),
        (2, 100, "PENDING"),
    ]
    # 到账批次主键(转入方新批次)已回填, 成本先沿用转出方
    line1, line2 = t["lines"]
    assert line1["received_lot_id"] == 4 and line1["received_cost_cents"] == 1050
    assert line2["received_lot_id"] == 5 and line2["received_cost_cents"] == 1100

    pos_b = client.get("/accounts/B/position").json()
    assert pos_b["total_qty"] == 1400 and pos_b["pending_cost_qty"] == 1100
    status_by_id = {l["lot_id"]: l["cost_status"] for l in pos_b["lots"]}
    assert status_by_id == {3: "VERIFIED", 4: "PENDING", 5: "PENDING"}

    # ---- 先卖(凭证未到): B 卖 1350, 按原顺序扣 自有300@1500 + 到账lot4 1000@1050 + lot5 50@1100 ----
    r = client.post("/accounts/B/sells", json={"qty": 1350})
    assert r.status_code == 201, r.text
    sell = r.json()
    assert [(l["lot_id"], l["qty"], l["cost_cents"]) for l in sell["lots"]] == [
        (3, 300, 1500),
        (4, 1000, 1050),
        (5, 50, 1100),
    ]
    receipt_total = 300 * 1500 + 1000 * 1050 + 50 * 1100
    assert sell["total_cost_cents"] == receipt_total == 1_555_000
    sell_id = sell["sell_id"]
    assert sell_id == 1

    # ---- 结算查询(核前): 不给总成本, 列明两个待核批次 ----
    r = client.get(f"/accounts/B/sells/{sell_id}/settlement")
    assert r.status_code == 200, r.text
    settlement = r.json()
    assert settlement["settlement_status"] == "COST_PENDING"
    assert settlement["all_batches_verified"] is False
    assert settlement["total_settlement_cost_cents"] is None
    assert settlement["receipt_total_cost_cents"] == 1_555_000
    assert {b["lot_id"] for b in settlement["pending_batches"]} == {4, 5}
    # 不限账户的别名路由同样可用
    r_alias = client.get(f"/sells/{sell_id}/settlement")
    assert r_alias.status_code == 200 and r_alias.json()["all_batches_verified"] is False

    # ---- 漏报退回: 只报原批次1, 缺原批次2 -> 400 且不改账 ----
    r = report_costs(client, 1, [{"lot_id": 1, "cost_cents": 1080}])
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "COST_REPORT_NOT_EXACT"
    assert detail["required_original_lot_ids"] == [1, 2]
    assert detail["missing_original_lot_ids"] == [2]
    # 转仓单仍待核, 成本照旧
    assert client.get("/transfers/1").json()["cost_status"] == "PENDING"
    pos_b = client.get("/accounts/B/position").json()
    lot5 = next(l for l in pos_b["lots"] if l["lot_id"] == 5)
    assert (lot5["cost_cents"], lot5["cost_status"], lot5["qty"]) == (1100, "PENDING", 50)
    assert client.get(f"/accounts/B/sells/{sell_id}/settlement").json()["all_batches_verified"] is False
    # GET 状态: 无凭证, 应报清单仍是 [1, 2]
    state = client.get("/transfers/1/costs").json()
    assert state["cost_status"] == "PENDING" and state["voucher"] is None
    assert state["required_original_lot_ids"] == [1, 2]

    # ---- 报齐: 原批次1 -> 1080, 原批次2 -> 1120, 整单生效 ----
    r = report_costs(
        client,
        1,
        [{"lot_id": 1, "cost_cents": 1080}, {"lot_id": 2, "cost_cents": 1120}],
    )
    assert r.status_code == 200, r.text
    ok = r.json()
    assert ok["cost_status"] == "CONFIRMED" and ok["effective"] is True
    assert [(a["lot_id"], a["received_lot_id"], a["reported_cost_cents"], a["cost_changed"]) for a in ok["applied"]] == [
        (1, 4, 1080, True),
        (2, 5, 1120, True),
    ]

    # ---- 补报成功后: 剩余股份按核定成本列账(lot5 剩 50 股 @1120 已核; lot4/ lot3 已售罄不在持仓) ----
    pos_b = client.get("/accounts/B/position").json()
    assert pos_b["total_qty"] == 50 and pos_b["pending_cost_qty"] == 0
    remaining = pos_b["lots"][0]
    assert (remaining["lot_id"], remaining["qty"], remaining["cost_cents"], remaining["cost_status"]) == (
        5, 50, 1120, "VERIFIED",
    )

    # ---- 卖出回执保留出单当时成本, 不被补报改写 ----
    receipt = client.get(f"/accounts/B/sells/{sell_id}").json()
    assert receipt["total_cost_cents"] == 1_555_000
    assert [(l["lot_id"], l["cost_cents"]) for l in receipt["lots"]] == [(3, 1500), (4, 1050), (5, 1100)]
    listed = client.get("/accounts/B/sells").json()
    assert listed[0]["total_cost_cents"] == 1_555_000

    # ---- 结算成本: 全部批次已核定 -> 按核定成本给总成本 ----
    settlement = client.get(f"/accounts/B/sells/{sell_id}/settlement").json()
    assert settlement["settlement_status"] == "SETTLED"
    assert settlement["all_batches_verified"] is True
    assert settlement["pending_batches"] == []
    # 300@1500 + 1000@1080(核定) + 50@1120(核定)
    assert settlement["total_settlement_cost_cents"] == 300 * 1500 + 1000 * 1080 + 50 * 1120 == 1_586_000
    assert {l["lot_id"]: l["settlement_cost_cents"] for l in settlement["lines"]} == {
        3: 1500, 4: 1080, 5: 1120,
    }

    # ---- 同样凭证重送(换条目顺序、用转入方批次主键) -> 返回原结果 replay ----
    r = client.post(
        "/transfers/1/costs",
        json={"costs": [
            {"lot_id": 5, "cost_cents": 1120},  # received_lot_id 也被接受, 规范到原批次 2
            {"lot_id": 4, "cost_cents": 1080},  # 规范到原批次 1
        ]},
    )
    assert r.status_code == 200, r.text
    replay = r.json()
    assert replay["replay"] is True
    assert [(a["lot_id"], a["reported_cost_cents"]) for a in replay["applied"]] == [(1, 1080), (2, 1120)]

    # ---- 改值重报 -> 409 退回, 账目不变 ----
    r = report_costs(
        client,
        1,
        [{"lot_id": 1, "cost_cents": 1099}, {"lot_id": 2, "cost_cents": 1120}],
    )
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["error"] == "COST_VOUCHER_CHANGED"
    settlement = client.get(f"/accounts/B/sells/{sell_id}/settlement").json()
    assert settlement["total_settlement_cost_cents"] == 1_586_000
    pos_b = client.get("/accounts/B/position").json()
    assert pos_b["lots"][0]["cost_cents"] == 1120


def test_cost_report_validation_guards(client):
    open_lot(client, "A", "2024-01-05", 1, 100, 1000)

    # 不存在的转仓单 -> 404
    r = report_costs(client, 99, [{"lot_id": 1, "cost_cents": 1000}])
    assert r.status_code == 404

    # 在途未签收 -> 409
    r = client.post("/transfers", json={"from_account": "A", "to_account": "B", "qty": 100})
    assert r.status_code == 201
    r = report_costs(client, 1, [{"lot_id": 1, "cost_cents": 1000}])
    assert r.status_code == 409 and "签收" in r.json()["detail"]

    # 签收 100(默认待核)
    r = client.post("/transfers/1/receipt", json={"received_qty": 100})
    assert r.status_code == 200 and r.json()["cost_status"] == "PENDING"

    # 未知原批次主键 -> 400 unknown
    r = report_costs(client, 1, [{"lot_id": 999, "cost_cents": 1000}])
    assert r.status_code == 400 and r.json()["detail"]["unknown_lot_ids"] == [999]

    # 同批次重复条目 -> 400 duplicate
    r = report_costs(
        client, 1,
        [{"lot_id": 1, "cost_cents": 1000}, {"lot_id": 1, "cost_cents": 1001}],
    )
    assert r.status_code == 400 and r.json()["detail"]["duplicate_lot_ids"]

    # 缺成本字段 -> 422
    r = report_costs(client, 1, [{"lot_id": 1}])
    assert r.status_code == 422

    # 空条目 -> 422
    r = client.post("/transfers/1/costs", json={"costs": []})
    assert r.status_code == 422

    # 裸列表报文与别名字段也能识别
    r = client.post("/transfers/1/costs", json=[{"lot_id": 1, "cost_cents": 1000}])
    assert r.status_code == 200, r.text
    assert r.json()["cost_status"] == "CONFIRMED"
    # 再用 lines 别名重送同值 -> replay
    r = client.post("/transfers/1/costs", json={"lines": [{"lot_id": 1, "cost": 1000}]})
    assert r.status_code == 200 and r.json()["replay"] is True


def test_receipt_verified_optin_and_zero_received(client):
    # 签收时凭证已到: cost_status=VERIFIED, 直接整单生效, 结算立即可用
    open_lot(client, "A", "2024-01-05", 1, 100, 1000)
    client.post("/transfers", json={"from_account": "A", "to_account": "B", "qty": 100})
    r = client.post("/transfers/1/receipt", json={"received_qty": 100, "cost_status": "VERIFIED"})
    assert r.status_code == 200 and r.json()["cost_status"] == "CONFIRMED"
    pos_b = client.get("/accounts/B/position").json()
    assert pos_b["pending_cost_qty"] == 0 and pos_b["lots"][0]["cost_status"] == "VERIFIED"

    r = client.post("/accounts/B/sells", json={"qty": 100})
    assert r.status_code == 201
    settlement = client.get("/accounts/B/sells/1/settlement").json()
    assert settlement["all_batches_verified"] is True
    assert settlement["total_settlement_cost_cents"] == 100 * 1000

    # 已核定单不接受补报/改值
    r = report_costs(client, 1, [{"lot_id": 1, "cost_cents": 999}])
    assert r.status_code == 409


def test_zero_received_transfer_has_no_cost_phase(client):
    open_lot(client, "A", "2024-01-05", 1, 100, 1000)
    client.post("/transfers", json={"from_account": "A", "to_account": "B", "qty": 100})
    r = client.post("/transfers/1/receipt", json={"received_qty": 0})
    assert r.status_code == 200 and r.json()["cost_status"] == "NONE"
    r = report_costs(client, 1, [{"lot_id": 1, "cost_cents": 1000}])
    assert r.status_code == 400 and "实收批次为 0" in r.json()["detail"]


def test_legacy_sqlite_volume_continues_and_costs_verified(tmp_path):
    """用基线旧 schema 建一个有数据的 SQLite 卷, 新代码应自动迁移且旧成本视为已核。"""
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE lots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account TEXT NOT NULL, buy_date TEXT NOT NULL, batch_no INTEGER NOT NULL,
            qty INTEGER NOT NULL CHECK (qty >= 0), frozen INTEGER NOT NULL DEFAULT 0 CHECK (frozen >= 0),
            cost_cents INTEGER NOT NULL, origin TEXT NOT NULL DEFAULT 'SYNTH', created_at TEXT NOT NULL
        );
        CREATE TABLE transfers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            from_account TEXT NOT NULL, to_account TEXT NOT NULL, symbol TEXT NOT NULL,
            qty_requested INTEGER NOT NULL, qty_received INTEGER, status TEXT NOT NULL,
            created_at TEXT NOT NULL, received_at TEXT
        );
        CREATE TABLE transfer_lots (
            transfer_id INTEGER NOT NULL REFERENCES transfers(id),
            lot_id INTEGER NOT NULL REFERENCES lots(id),
            qty_frozen INTEGER NOT NULL, qty_received INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (transfer_id, lot_id)
        );
        CREATE TABLE sells (
            id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT NOT NULL, symbol TEXT NOT NULL,
            qty INTEGER NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE sell_lots (
            sell_id INTEGER NOT NULL REFERENCES sells(id), lot_id INTEGER NOT NULL REFERENCES lots(id),
            qty INTEGER NOT NULL, cost_cents INTEGER NOT NULL, buy_date TEXT NOT NULL, batch_no INTEGER NOT NULL,
            PRIMARY KEY (sell_id, lot_id)
        );
        INSERT INTO lots VALUES
            (1,'A','2024-01-05',1,100,0,1050,'SYNTH','2024-01-01T00:00:00+00:00'),
            (2,'B','2023-12-20',1,0,0,1500,'SYNTH','2023-12-20T00:00:00+00:00'),
            (3,'B','2024-01-05',1,200,0,1050,'TRANSFER','2024-01-10T00:00:00+00:00');
        INSERT INTO transfers VALUES
            (1,'A','B','SIMU',900,900,'RECEIVED','2024-01-09T00:00:00+00:00','2024-01-10T00:00:00+00:00');
        INSERT INTO transfer_lots VALUES (1,1,900,900);
        INSERT INTO sells VALUES (1,'B','SIMU',1000,'2024-01-11T00:00:00+00:00');
        INSERT INTO sell_lots VALUES
            (1,2,300,1500,'2023-12-20',1),
            (1,3,700,1050,'2024-01-05',1);
        """
    )
    conn.commit()
    conn.close()

    app = create_app(str(db_path))
    with TestClient(app) as client:
        # 迁移后旧批次全部视为已核
        pos_b = client.get("/accounts/B/position").json()
        assert pos_b["pending_cost_qty"] == 0
        assert {l["lot_id"]: l["cost_status"] for l in pos_b["lots"]} == {3: "VERIFIED"}  # lot2 已售罄
        # 旧签收单整单视为成本生效
        t = client.get("/transfers/1").json()
        assert t["cost_status"] == "CONFIRMED"
        # 旧卖出回执按旧成本直接给出结算总成本
        settlement = client.get("/accounts/B/sells/1/settlement").json()
        assert settlement["all_batches_verified"] is True
        assert settlement["total_settlement_cost_cents"] == 300 * 1500 + 700 * 1050 == 1_185_000
        # 旧卷单不接受补报改值
        r = report_costs(client, 1, [{"lot_id": 1, "cost_cents": 9999}])
        assert r.status_code == 409
        # 服务在旧卷上可继续开账/交易
        r = client.post(
            "/accounts/B/lots",
            json={"buy_date": "2024-03-01", "batch_no": 1, "qty": 50, "cost_cents": 800},
        )
        assert r.status_code == 201, r.text
        assert r.json()["cost_status"] == "VERIFIED"
        assert client.get("/docs").status_code == 200
