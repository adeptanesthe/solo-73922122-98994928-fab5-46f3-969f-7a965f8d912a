"""券商模拟盘 · 股票转仓 API(含成本凭证补报/核定).

规则要点:
- 单标的(SYMBOL)、两账户(TRANSFER_FROM -> TRANSFER_TO)单向转仓, 每次只挂一笔在途转仓。
- 账户用"合成买入批次"开账: 每批含买入日、批次号、股数、每股成本(整数分)。
- 扣减顺序(冻结/卖出/签收共用): 买入日升序, 同日按批次号升序, 再按批次主键升序兜底。
- 申请转仓即按上述顺序冻结; 在途期间转出方只能卖未冻结股份, 转入方只能卖已到账股份。
- 签收按原冻结顺序转入实收股数(可为 0, 不超过申请股数), 余股解冻;
  到账批次保留原买入日、批次号, 成本先沿用转出方(实收批次标 cost_status=PENDING 成本待核)。
- 成本凭证到后按转仓单号补报: 每条填"原批次主键"(转仓明细 lines[].lot_id)与整数分每股成本;
  实收批次恰好报齐(不多不少不重)才整单生效, 任一校验失败整体回滚、不改账。
- 同一凭证重送返回原结果(replay); 核定生效后改值重报一律 409 退回。
- 补报成功后到账批次按核定成本列账(剩余股份用新成本); 卖出回执保留卖出入账当时的成本快照, 出单后不变。
- 按卖出回执号查结算成本: 所用批次全部 cost_status=VERIFIED 才给总成本, 否则列明待核批次。
- 旧 SQLite 卷直接续用(自动加列迁移); 旧数据里的原有成本一律视为已核(VERIFIED)。
- 签收失败(校验不通过)时两边持仓与冻结量不变; 同一转仓重复签收只入账一次(幂等)。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from typing import Any, Iterator, Literal, Optional, Union

from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, ValidationError, Field, model_validator

SYMBOL = os.environ.get("SIMU_SYMBOL", "SIMU")
TRANSFER_FROM = os.environ.get("TRANSFER_FROM", "A")
TRANSFER_TO = os.environ.get("TRANSFER_TO", "B")
ACCOUNTS = (TRANSFER_FROM, TRANSFER_TO)
DEFAULT_DB_PATH = os.environ.get("DB_PATH", "simu.db")

# 批次成本状态: VERIFIED=成本已核定(合成开账/旧卷沿用/凭证报齐); PENDING=成本待核(签收时凭证未到)
COST_VERIFIED = "VERIFIED"
COST_PENDING = "PENDING"
# 转仓单成本阶段: NONE=尚无实收成本阶段(在途/实收0); PENDING=已签收但凭证未报齐; CONFIRMED=整单生效
TC_NONE = "NONE"
TC_PENDING = "PENDING"
TC_CONFIRMED = "CONFIRMED"

SCHEMA = """
CREATE TABLE IF NOT EXISTS lots (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    account        TEXT NOT NULL,
    buy_date       TEXT NOT NULL,              -- ISO 日期, 字典序即时间序
    batch_no       INTEGER NOT NULL,
    qty            INTEGER NOT NULL CHECK (qty >= 0),
    frozen         INTEGER NOT NULL DEFAULT 0 CHECK (frozen >= 0),
    cost_cents     INTEGER NOT NULL,           -- 每股成本, 整数分(待核时为沿用的转出方成本)
    cost_status    TEXT NOT NULL DEFAULT 'VERIFIED',  -- VERIFIED / PENDING
    cost_verified_at TEXT,                    -- 成本核定时间(UTC ISO)
    origin         TEXT NOT NULL DEFAULT 'SYNTH',  -- SYNTH=合成开账, TRANSFER=转仓到账
    created_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS transfers (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    from_account     TEXT NOT NULL,
    to_account       TEXT NOT NULL,
    symbol           TEXT NOT NULL,
    qty_requested    INTEGER NOT NULL,
    qty_received     INTEGER,                  -- 在途时为 NULL
    status           TEXT NOT NULL,            -- IN_FLIGHT / RECEIVED
    cost_status      TEXT NOT NULL DEFAULT 'NONE',  -- NONE / PENDING / CONFIRMED
    created_at       TEXT NOT NULL,
    received_at      TEXT,
    cost_confirmed_at TEXT
);
CREATE TABLE IF NOT EXISTS transfer_lots (
    transfer_id      INTEGER NOT NULL REFERENCES transfers(id),
    lot_id           INTEGER NOT NULL REFERENCES lots(id),   -- 原批次主键(转出方批次)
    qty_frozen       INTEGER NOT NULL,
    qty_received     INTEGER NOT NULL DEFAULT 0,
    received_lot_id  INTEGER REFERENCES lots(id),          -- 签收后转入方到账批次主键
    PRIMARY KEY (transfer_id, lot_id)
);
CREATE TABLE IF NOT EXISTS transfer_cost_vouchers (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    transfer_id   INTEGER NOT NULL UNIQUE REFERENCES transfers(id),  -- 每单仅一份生效凭证
    payload_hash  TEXT NOT NULL,             -- 规范化凭证的 sha256(同凭证重放判定)
    payload_json  TEXT NOT NULL,             -- 规范化后的凭证条目
    result_json   TEXT NOT NULL,              -- 首次核定成功的原始响应(重送原样返回)
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sells (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    account    TEXT NOT NULL,
    symbol     TEXT NOT NULL,
    qty        INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sell_lots (
    sell_id    INTEGER NOT NULL REFERENCES sells(id),
    lot_id     INTEGER NOT NULL REFERENCES lots(id),
    qty        INTEGER NOT NULL,
    cost_cents INTEGER NOT NULL,              -- 卖出入账当时的每股成本快照, 出单后不改
    buy_date   TEXT NOT NULL,
    batch_no   INTEGER NOT NULL,
    PRIMARY KEY (sell_id, lot_id)
);
"""

# 冻结/卖出/签收共用的扣减顺序
LOT_ORDER = "buy_date ASC, batch_no ASC, id ASC"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """旧 SQLite 卷续用: 缺列补列; 旧数据的原有成本一律视为已核。"""
    lot_cols = _table_columns(conn, "lots")
    if "cost_status" not in lot_cols:
        # 带 DEFAULT 的 ADD COLUMN 会把存量行全部置为 VERIFIED —— 原有成本视为已核
        conn.execute(
            "ALTER TABLE lots ADD COLUMN cost_status TEXT NOT NULL DEFAULT 'VERIFIED'"
        )
    if "cost_verified_at" not in lot_cols:
        conn.execute("ALTER TABLE lots ADD COLUMN cost_verified_at TEXT")

    t_cols = _table_columns(conn, "transfers")
    if "cost_status" not in t_cols:
        conn.execute(
            "ALTER TABLE transfers ADD COLUMN cost_status TEXT NOT NULL DEFAULT 'NONE'"
        )
    if "cost_confirmed_at" not in t_cols:
        conn.execute("ALTER TABLE transfers ADD COLUMN cost_confirmed_at TEXT")

    tl_cols = _table_columns(conn, "transfer_lots")
    if "received_lot_id" not in tl_cols:
        conn.execute("ALTER TABLE transfer_lots ADD COLUMN received_lot_id INTEGER")

    # 旧卷中已签收的转仓单: 其到账批次成本随 lots 默认值已是 VERIFIED, 整单视为成本生效
    conn.execute(
        "UPDATE transfers SET cost_status = 'CONFIRMED', "
        "cost_confirmed_at = COALESCE(cost_confirmed_at, received_at, created_at) "
        "WHERE status = 'RECEIVED' AND cost_status = 'NONE'"
    )
    # 防御: 任何非 PENDING 的存量批次都按已核处理
    conn.execute(
        "UPDATE lots SET cost_status = 'VERIFIED' "
        "WHERE cost_status IS NULL OR cost_status NOT IN ('VERIFIED', 'PENDING')"
    )


class Store:
    """SQLite 存取。单进程内用一把锁串行化写操作, 配合事务保证一致性。"""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self.lock = threading.Lock()
        directory = os.path.dirname(os.path.abspath(db_path))
        os.makedirs(directory, exist_ok=True)
        conn = self.connect()
        try:
            conn.executescript(SCHEMA)
            _migrate_schema(conn)
            conn.commit()
        finally:
            conn.close()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        """持锁 + 事务: 异常时整体回滚, 保证失败时持仓与冻结照旧。"""
        with self.lock:
            conn = self.connect()
            try:
                with conn:
                    yield conn
            finally:
                conn.close()


# ---------- 请求模型 ----------

class LotIn(BaseModel):
    buy_date: date = Field(description="买入日 YYYY-MM-DD")
    batch_no: int = Field(ge=0, description="批次号, 同日内按它升序扣减")
    qty: int = Field(gt=0, description="股数")
    cost_cents: int = Field(ge=0, description="每股成本, 整数分")


class TransferIn(BaseModel):
    from_account: str
    to_account: str
    qty: int = Field(gt=0, description="申请转出股数")


class ReceiptIn(BaseModel):
    received_qty: int = Field(ge=0, description="实收股数, 可为 0, 不超过申请股数")
    cost_status: Literal["PENDING", "VERIFIED"] = Field(
        default="PENDING",
        description=(
            "实收批次成本状态: 默认 PENDING=凭证未到, 标为成本待核并先沿用转出方成本;"
            "VERIFIED=签收时成本凭证已到, 沿用成本直接视为核定"
        ),
    )


class SellIn(BaseModel):
    qty: int = Field(gt=0, description="卖出股数")


class CostLineIn(BaseModel):
    """一条成本凭证: 原批次主键 + 以分计的整数每股成本。"""

    model_config = ConfigDict(extra="allow")

    lot_id: Optional[int] = Field(default=None, gt=0, description="原批次主键(转仓明细 lot_id)")
    cost_cents: Optional[int] = Field(default=None, ge=0, description="核定每股成本, 整数分")

    @model_validator(mode="before")
    @classmethod
    def _accept_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if data.get("lot_id") is None:
                for key in (
                    "original_lot_id",
                    "source_lot_id",
                    "batch_lot_id",
                    "origin_lot_id",
                    "ref_lot_id",
                ):
                    if key in data and data[key] is not None:
                        data = {**data, "lot_id": data[key]}
                        break
            if data.get("cost_cents") is None:
                for key in (
                    "cost",
                    "unit_cost_cents",
                    "cost_per_share_cents",
                    "unit_cost",
                    "confirmed_cost_cents",
                ):
                    if key in data and data[key] is not None:
                        data = {**data, "cost_cents": data[key]}
                        break
        return data

    def require(self) -> "CostLineIn":
        if self.lot_id is None or self.cost_cents is None:
            raise HTTPException(
                status_code=422,
                detail="每条成本必须包含原批次主键 lot_id 与整数分每股成本 cost_cents",
            )
        return self


class CostReportIn(BaseModel):
    """成本凭证报文: {"costs": [{"lot_id": 原批次主键, "cost_cents": 整数分}, ...]}。"""

    model_config = ConfigDict(extra="allow")

    costs: Optional[list[CostLineIn]] = None
    # 兼容常见的条目键名
    lines: Optional[list[CostLineIn]] = None
    items: Optional[list[CostLineIn]] = None
    entries: Optional[list[CostLineIn]] = None
    voucher: Optional[list[CostLineIn]] = None


CostReportBody = Union[CostReportIn, list[CostLineIn]]


def _extract_cost_lines(body: CostReportBody) -> list[CostLineIn]:
    if isinstance(body, list):
        raw_lines = body
    else:
        raw_lines = body.costs
        if raw_lines is None:
            for attr in ("lines", "items", "entries", "voucher"):
                candidate = getattr(body, attr)
                if candidate:
                    raw_lines = candidate
                    break
        if raw_lines is None:
            for value in (body.model_extra or {}).values():
                if isinstance(value, list) and value and isinstance(value[0], dict):
                    raw_lines = [CostLineIn(**item) for item in value]
                    break
    if not raw_lines:
        raise HTTPException(
            status_code=422,
            detail="成本凭证条目为空: 请提交 {\"costs\": [{\"lot_id\": 原批次主键, \"cost_cents\": 整数分}]}",
        )
    lines = []
    for item in raw_lines:
        if isinstance(item, CostLineIn):
            lines.append(item.require())
        else:
            try:
                lines.append(CostLineIn(**item).require())
            except ValidationError as exc:
                raise HTTPException(status_code=422, detail=f"成本条目格式无效: {exc.errors()}")
    return lines


def _canonical_voucher(entries: list[dict[str, int]]) -> str:
    """按原批次主键排序后规范化, 使条目顺序不同的同一凭证得到同一哈希。"""
    normalized = sorted(
        ({"lot_id": int(e["lot_id"]), "cost_cents": int(e["cost_cents"])} for e in entries),
        key=lambda e: e["lot_id"],
    )
    return json.dumps({"costs": normalized}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# ---------- 视图组装 ----------

def _lot_dict(row: sqlite3.Row) -> dict:
    return {
        "lot_id": row["id"],
        "buy_date": row["buy_date"],
        "batch_no": row["batch_no"],
        "cost_cents": row["cost_cents"],
        "cost_status": row["cost_status"],
        "cost_verified_at": row["cost_verified_at"] if "cost_verified_at" in row.keys() else None,
        "qty": row["qty"],
        "frozen": row["frozen"],
        "available": row["qty"] - row["frozen"],
        "origin": row["origin"],
    }


def _transfer_view(conn: sqlite3.Connection, transfer_id: int) -> dict:
    t = conn.execute("SELECT * FROM transfers WHERE id = ?", (transfer_id,)).fetchone()
    if t is None:
        raise HTTPException(404, f"转仓单 {transfer_id} 不存在")
    lines = conn.execute(
        """
        SELECT tl.lot_id, tl.qty_frozen, tl.qty_received, tl.received_lot_id,
               l.buy_date, l.batch_no, l.cost_cents AS carried_cost_cents,
               rl.cost_cents AS received_cost_cents, rl.cost_status AS cost_status,
               rl.cost_verified_at AS cost_verified_at
        FROM transfer_lots tl
        JOIN lots l ON l.id = tl.lot_id
        LEFT JOIN lots rl ON rl.id = tl.received_lot_id
        WHERE tl.transfer_id = ?
        ORDER BY l.buy_date ASC, l.batch_no ASC, l.id ASC
        """,
        (transfer_id,),
    ).fetchall()
    return {
        "transfer_id": t["id"],
        "from_account": t["from_account"],
        "to_account": t["to_account"],
        "symbol": t["symbol"],
        "qty_requested": t["qty_requested"],
        "qty_received": t["qty_received"],
        "status": t["status"],
        "cost_status": t["cost_status"],
        "cost_confirmed_at": t["cost_confirmed_at"],
        "created_at": t["created_at"],
        "received_at": t["received_at"],
        # lot_id 即"原批次主键"(转出方批次); qty_received>0 的行才是实收批次
        "lines": [dict(line) for line in lines],
    }


def _sell_view(conn: sqlite3.Connection, sell_id: int) -> dict:
    s = conn.execute("SELECT * FROM sells WHERE id = ?", (sell_id,)).fetchone()
    if s is None:
        raise HTTPException(404, f"卖出单 {sell_id} 不存在")
    lines = conn.execute(
        "SELECT lot_id, buy_date, batch_no, qty, cost_cents FROM sell_lots WHERE sell_id = ? ORDER BY buy_date ASC, batch_no ASC, lot_id ASC",
        (sell_id,),
    ).fetchall()
    lots = [dict(line) for line in lines]
    total_cost = sum(line["qty"] * line["cost_cents"] for line in lots)
    return {
        "sell_id": s["id"],
        "account": s["account"],
        "symbol": s["symbol"],
        "qty": s["qty"],
        "lots": lots,  # 卖出回执: 所用批次与"出单当时"成本快照
        "total_cost_cents": total_cost,
        "avg_cost_cents": round(total_cost / s["qty"], 4) if s["qty"] else 0,
        "created_at": s["created_at"],
    }


def _settlement_view(conn: sqlite3.Connection, sell_id: int) -> dict:
    """按回执号查结算成本: 所用批次全部核定才给总成本, 否则列明待核批次。"""
    s = conn.execute("SELECT * FROM sells WHERE id = ?", (sell_id,)).fetchone()
    if s is None:
        raise HTTPException(404, f"卖出回执 {sell_id} 不存在")
    rows = conn.execute(
        """
        SELECT sl.lot_id, sl.qty,
               sl.cost_cents AS receipt_cost_cents,
               sl.buy_date, sl.batch_no,
               l.cost_cents AS current_cost_cents,
               l.cost_status AS cost_status
        FROM sell_lots sl JOIN lots l ON l.id = sl.lot_id
        WHERE sl.sell_id = ?
        ORDER BY sl.buy_date ASC, sl.batch_no ASC, sl.lot_id ASC
        """,
        (sell_id,),
    ).fetchall()
    lines = [dict(r) for r in rows]
    receipt_total = sum(l["qty"] * l["receipt_cost_cents"] for l in lines)
    pending = [l for l in lines if l["cost_status"] != COST_VERIFIED]
    all_verified = not pending
    settled_total = sum(l["qty"] * l["current_cost_cents"] for l in lines) if all_verified else None
    for line in lines:
        line["settlement_cost_cents"] = line["current_cost_cents"] if all_verified else None
    return {
        "sell_id": s["id"],
        "account": s["account"],
        "symbol": s["symbol"],
        "qty": s["qty"],
        "settlement_status": "SETTLED" if all_verified else "COST_PENDING",
        "all_batches_verified": all_verified,
        # 卖出回执原口径: 出单当时成本, 永久保留
        "receipt_total_cost_cents": receipt_total,
        # 结算口径: 所用批次均已核定后, 按核定成本计算的总成本
        "total_settlement_cost_cents": settled_total,
        "avg_settlement_cost_cents": (
            round(settled_total / s["qty"], 4) if all_verified and s["qty"] else None
        ),
        "lines": lines,
        "pending_batches": pending,
        "message": (
            "所用批次均已核定成本, 给出结算总成本"
            if all_verified
            else f"所用批次中有 {len(pending)} 个成本待核, 暂不能给出结算总成本, 见 pending_batches"
        ),
        "created_at": s["created_at"],
    }


def _available_lots(conn: sqlite3.Connection, account: str) -> list[sqlite3.Row]:
    return conn.execute(
        f"SELECT * FROM lots WHERE account = ? AND qty - frozen > 0 ORDER BY {LOT_ORDER}",
        (account,),
    ).fetchall()


def _check_account(account: str) -> None:
    if account not in ACCOUNTS:
        raise HTTPException(400, f"未知账户 {account!r}, 本模拟盘仅支持账户 {list(ACCOUNTS)}")


# ---------- 应用工厂 ----------

def create_app(db_path: Optional[str] = None) -> FastAPI:
    store = Store(db_path or DEFAULT_DB_PATH)
    app = FastAPI(
        title="券商模拟盘 · 股票转仓 API",
        version="1.1.0",
        description=(
            f"单标的 `{SYMBOL}`, 账户 `{TRANSFER_FROM}` -> `{TRANSFER_TO}` 单向转仓, 每次只挂一笔。"
            "冻结/卖出按买入日、批次号升序扣减; 签收支持不足额且幂等。"
            "支持成本凭证补报: 签收时实收批次可标 `PENDING` 成本待核(先沿用转出方成本, 可先卖);"
            "凭证到后 `POST /transfers/{id}/costs` 按原批次主键报齐, 整单生效;"
            "`GET /accounts/{account}/sells/{sell_id}/settlement` 按回执号查结算成本。"
        ),
    )

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/docs")

    # ----- 开账: 合成买入批次(成本默认已核) -----
    @app.post("/accounts/{account}/lots", status_code=201, summary="合成买入批次开账")
    def create_lot(account: str, body: LotIn):
        _check_account(account)
        with store.session() as conn:
            cur = conn.execute(
                "INSERT INTO lots (account, buy_date, batch_no, qty, cost_cents, cost_status,"
                " cost_verified_at, origin, created_at)"
                " VALUES (?, ?, ?, ?, ?, 'VERIFIED', ?, 'SYNTH', ?)",
                (
                    account,
                    body.buy_date.isoformat(),
                    body.batch_no,
                    body.qty,
                    body.cost_cents,
                    _now(),
                    _now(),
                ),
            )
            row = conn.execute("SELECT * FROM lots WHERE id = ?", (cur.lastrowid,)).fetchone()
            return _lot_dict(row)

    # ----- 持仓查询 -----
    @app.get("/accounts/{account}/position", summary="持仓(含冻结/可用/成本核定状态)查询")
    def position(account: str):
        _check_account(account)
        with closing(store.connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM lots WHERE account = ? AND (qty > 0 OR frozen > 0) ORDER BY {LOT_ORDER}",
                (account,),
            ).fetchall()
        lots = [_lot_dict(r) for r in rows]
        return {
            "account": account,
            "symbol": SYMBOL,
            "lots": lots,
            "total_qty": sum(l["qty"] for l in lots),
            "total_frozen": sum(l["frozen"] for l in lots),
            "total_available": sum(l["available"] for l in lots),
            "pending_cost_qty": sum(l["qty"] for l in lots if l["cost_status"] == COST_PENDING),
        }

    # ----- 卖出: 按买入日/批次号升序扣减未冻结股份, 回执列出所用批次与当时成本快照 -----
    @app.post("/accounts/{account}/sells", status_code=201, summary="卖出(回执含批次与出单当时成本)")
    def sell(account: str, body: SellIn):
        _check_account(account)
        with store.session() as conn:
            rows = _available_lots(conn, account)
            available = sum(r["qty"] - r["frozen"] for r in rows)
            if available < body.qty:
                raise HTTPException(409, f"可卖股份不足: 申请卖出 {body.qty}, 可用 {available}(在途冻结部分不可卖)")
            cur = conn.execute(
                "INSERT INTO sells (account, symbol, qty, created_at) VALUES (?, ?, ?, ?)",
                (account, SYMBOL, body.qty, _now()),
            )
            sell_id = cur.lastrowid
            remaining = body.qty
            for r in rows:
                if remaining == 0:
                    break
                take = min(r["qty"] - r["frozen"], remaining)
                conn.execute("UPDATE lots SET qty = qty - ? WHERE id = ?", (take, r["id"]))
                # 成本取卖出入账当时批次上的成本(待核批次即沿用的转出方成本), 快照进 sell_lots
                conn.execute(
                    "INSERT INTO sell_lots (sell_id, lot_id, qty, cost_cents, buy_date, batch_no)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (sell_id, r["id"], take, r["cost_cents"], r["buy_date"], r["batch_no"]),
                )
                remaining -= take
            return _sell_view(conn, sell_id)

    @app.get("/accounts/{account}/sells", summary="卖出回执列表")
    def list_sells(account: str):
        _check_account(account)
        with closing(store.connect()) as conn:
            ids = [r["id"] for r in conn.execute("SELECT id FROM sells WHERE account = ? ORDER BY id", (account,))]
            return [_sell_view(conn, sid) for sid in ids]

    @app.get("/accounts/{account}/sells/{sell_id}", summary="卖出回执详情(成本为出单当时快照, 保留原样)")
    def get_sell(account: str, sell_id: int):
        _check_account(account)
        with closing(store.connect()) as conn:
            s = conn.execute("SELECT account FROM sells WHERE id = ?", (sell_id,)).fetchone()
            if s is None:
                raise HTTPException(404, f"卖出单 {sell_id} 不存在")
            if s["account"] != account:
                raise HTTPException(404, f"卖出回执 {sell_id} 不属于账户 {account}")
            return _sell_view(conn, sell_id)

    @app.get(
        "/accounts/{account}/sells/{sell_id}/settlement",
        summary="按回执号查结算成本(所用批次全部核定才给总成本, 否则列明待核批次)",
    )
    def sell_settlement(account: str, sell_id: int):
        _check_account(account)
        with closing(store.connect()) as conn:
            s = conn.execute("SELECT account FROM sells WHERE id = ?", (sell_id,)).fetchone()
            if s is None:
                raise HTTPException(404, f"卖出回执 {sell_id} 不存在")
            if s["account"] != account:
                raise HTTPException(404, f"卖出回执 {sell_id} 不属于账户 {account}")
            return _settlement_view(conn, sell_id)

    @app.get("/sells/{sell_id}/settlement", summary="按回执号查结算成本(不限账户别名)")
    def sell_settlement_by_id(sell_id: int):
        with closing(store.connect()) as conn:
            return _settlement_view(conn, sell_id)

    @app.get("/sells/{sell_id}", include_in_schema=False)
    def get_sell_by_id(sell_id: int):
        with closing(store.connect()) as conn:
            return _sell_view(conn, sell_id)

    # ----- 申请转仓: 冻结股份, 每次只挂一笔 -----
    @app.post("/transfers", status_code=201, summary="申请转仓(按买入日/批次号升序冻结)")
    def apply_transfer(body: TransferIn):
        if body.from_account != TRANSFER_FROM or body.to_account != TRANSFER_TO:
            raise HTTPException(400, f"仅支持 {TRANSFER_FROM} -> {TRANSFER_TO} 单向转仓")
        with store.session() as conn:
            inflight = conn.execute(
                "SELECT COUNT(*) AS c FROM transfers WHERE status = 'IN_FLIGHT'"
            ).fetchone()["c"]
            if inflight:
                raise HTTPException(409, "已有在途转仓, 每次只挂一笔, 请签收后再申请")
            rows = _available_lots(conn, body.from_account)
            available = sum(r["qty"] - r["frozen"] for r in rows)
            if available < body.qty:
                raise HTTPException(409, f"可转股份不足: 申请 {body.qty}, 可用 {available}")
            cur = conn.execute(
                "INSERT INTO transfers (from_account, to_account, symbol, qty_requested, status,"
                " cost_status, created_at) VALUES (?, ?, ?, ?, 'IN_FLIGHT', 'NONE', ?)",
                (body.from_account, body.to_account, SYMBOL, body.qty, _now()),
            )
            transfer_id = cur.lastrowid
            remaining = body.qty
            for r in rows:
                if remaining == 0:
                    break
                take = min(r["qty"] - r["frozen"], remaining)
                conn.execute("UPDATE lots SET frozen = frozen + ? WHERE id = ?", (take, r["id"]))
                conn.execute(
                    "INSERT INTO transfer_lots (transfer_id, lot_id, qty_frozen) VALUES (?, ?, ?)",
                    (transfer_id, r["id"], take),
                )
                remaining -= take
            return _transfer_view(conn, transfer_id)

    @app.get("/transfers", summary="转仓单列表")
    def list_transfers():
        with closing(store.connect()) as conn:
            ids = [r["id"] for r in conn.execute("SELECT id FROM transfers ORDER BY id")]
            return [_transfer_view(conn, tid) for tid in ids]

    @app.get("/transfers/{transfer_id}", summary="转仓单详情(含各行原批次主键与成本核定状态)")
    def get_transfer(transfer_id: int):
        with closing(store.connect()) as conn:
            return _transfer_view(conn, transfer_id)

    # ----- 签收: 按原顺序转入实收股数, 余股解冻; 实收批次可标成本待核; 幂等 -----
    @app.post(
        "/transfers/{transfer_id}/receipt",
        summary="签收(不足额入账/余股解冻/幂等; 实收批次可标成本待核)",
    )
    def receipt(transfer_id: int, body: ReceiptIn):
        mark_pending = body.cost_status == COST_PENDING
        with store.session() as conn:
            t = conn.execute("SELECT * FROM transfers WHERE id = ?", (transfer_id,)).fetchone()
            if t is None:
                raise HTTPException(404, f"转仓单 {transfer_id} 不存在")
            if t["status"] == "RECEIVED":
                # 幂等: 同一签收重送只入账一次, 直接返回已入账结果
                if body.received_qty != t["qty_received"]:
                    raise HTTPException(
                        409,
                        f"转仓单 {transfer_id} 已签收 {t['qty_received']} 股, "
                        f"与本次实收 {body.received_qty} 不一致, 持仓未变动",
                    )
                result = _transfer_view(conn, transfer_id)
                result["replay"] = True
                result["message"] = "重复签收: 已入账结果原样返回, 未重复入账"
                return result
            if body.received_qty > t["qty_requested"]:
                raise HTTPException(
                    400,
                    f"实收 {body.received_qty} 超过申请 {t['qty_requested']}, 签收被拒绝, 持仓与冻结未变动",
                )
            lines = conn.execute(
                """
                SELECT tl.lot_id, tl.qty_frozen, l.buy_date, l.batch_no, l.cost_cents
                FROM transfer_lots tl JOIN lots l ON l.id = tl.lot_id
                WHERE tl.transfer_id = ?
                ORDER BY l.buy_date ASC, l.batch_no ASC, l.id ASC
                """,
                (transfer_id,),
            ).fetchall()
            remaining = body.received_qty
            any_received = False
            for line in lines:
                take = min(line["qty_frozen"], remaining)
                remaining -= take
                # 转出方: 实收部分扣减, 该批冻结全部解除(余股解冻回可卖)
                conn.execute(
                    "UPDATE lots SET qty = qty - ?, frozen = frozen - ? WHERE id = ?",
                    (take, line["qty_frozen"], line["lot_id"]),
                )
                received_lot_id: Optional[int] = None
                if take:
                    any_received = True
                    # 转入方到账批次: 保留原买入日、批次号; 成本先沿用转出方, 按签收要求标待核/已核
                    cur = conn.execute(
                        "INSERT INTO lots (account, buy_date, batch_no, qty, cost_cents,"
                        " cost_status, cost_verified_at, origin, created_at)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, 'TRANSFER', ?)",
                        (
                            t["to_account"],
                            line["buy_date"],
                            line["batch_no"],
                            take,
                            line["cost_cents"],
                            COST_PENDING if mark_pending else COST_VERIFIED,
                            None if mark_pending else _now(),
                            _now(),
                        ),
                    )
                    received_lot_id = cur.lastrowid
                conn.execute(
                    "UPDATE transfer_lots SET qty_received = ?, received_lot_id = ?"
                    " WHERE transfer_id = ? AND lot_id = ?",
                    (take, received_lot_id, transfer_id, line["lot_id"]),
                )
            if not any_received:
                cost_stage = TC_NONE
                cost_confirmed_at: Optional[str] = None
            elif mark_pending:
                cost_stage = TC_PENDING
                cost_confirmed_at = None
            else:
                cost_stage = TC_CONFIRMED
                cost_confirmed_at = _now()
            conn.execute(
                "UPDATE transfers SET status = 'RECEIVED', qty_received = ?, received_at = ?,"
                " cost_status = ?, cost_confirmed_at = ? WHERE id = ?",
                (body.received_qty, _now(), cost_stage, cost_confirmed_at, transfer_id),
            )
            result = _transfer_view(conn, transfer_id)
            if cost_stage == TC_PENDING:
                result["message"] = (
                    "签收成功: 本单实收批次已标为成本待核, 暂沿用转出方成本并可按原顺序卖出;"
                    " 凭证到后调用 POST /transfers/{transfer_id}/costs 按原批次主键补报"
                )
            elif cost_stage == TC_CONFIRMED:
                result["message"] = "签收成功: 实收批次成本随签收直接视为已核定"
            else:
                result["message"] = "签收成功: 实收 0 股, 无到账批次与成本待核项"
            return result

    # ----- 成本凭证补报: 实收批次恰好报齐才整单生效; 同凭证重放; 改值拒绝 -----
    @app.post(
        "/transfers/{transfer_id}/costs",
        status_code=200,
        summary="补报成本凭证(按原批次主键; 报齐才整单生效; 同凭证重送返原结果; 改值退回)",
    )
    @app.post("/transfers/{transfer_id}/cost", include_in_schema=False)
    @app.post("/transfers/{transfer_id}/cost-report", include_in_schema=False)
    def report_costs(transfer_id: int, body: CostReportBody):
        entries = _extract_cost_lines(body)
        with store.session() as conn:
            t = conn.execute("SELECT * FROM transfers WHERE id = ?", (transfer_id,)).fetchone()
            if t is None:
                raise HTTPException(404, f"转仓单 {transfer_id} 不存在")
            if t["status"] != "RECEIVED":
                raise HTTPException(
                    409,
                    f"转仓单 {transfer_id} 仍在途(未签收), 请先完成签收再补报成本",
                )

            tl_rows = conn.execute(
                """
                SELECT tl.lot_id AS original_lot_id, tl.received_lot_id, tl.qty_received,
                       l.buy_date, l.batch_no, l.cost_cents AS carried_cost_cents
                FROM transfer_lots tl JOIN lots l ON l.id = tl.lot_id
                WHERE tl.transfer_id = ?
                ORDER BY l.buy_date ASC, l.batch_no ASC, l.id ASC
                """,
                (transfer_id,),
            ).fetchall()
            received = [r for r in tl_rows if (r["qty_received"] or 0) > 0]
            if not received:
                raise HTTPException(
                    400,
                    f"转仓单 {transfer_id} 实收批次为 0, 没有需要补报成本的批次",
                )

            by_original = {r["original_lot_id"]: r for r in received}
            by_received = {
                r["received_lot_id"]: r for r in received if r["received_lot_id"] is not None
            }
            required_ids = sorted(by_original)

            submitted: dict[int, int] = {}  # 规范到原批次主键 -> 申报成本
            duplicate_keys: list[int] = []
            unknown_keys: list[int] = []
            for entry in entries:
                key = entry.lot_id  # type: ignore[union-attr]  # require() 已保证非 None
                if key in by_original:
                    canon = key
                elif key in by_received:
                    canon = by_received[key]["original_lot_id"]
                else:
                    unknown_keys.append(key)
                    continue
                if canon in submitted:
                    duplicate_keys.append(key)
                submitted[canon] = entry.cost_cents  # type: ignore[assignment]

            missing_ids = sorted(set(required_ids) - set(submitted))
            if duplicate_keys or missing_ids or unknown_keys:
                # 校验失败: 尚未做任何写操作, 事务回滚也不会改账
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "COST_REPORT_NOT_EXACT",
                        "message": (
                            "成本凭证未报齐或条目无效: 实收批次必须按原批次主键恰好报一次;"
                            " 本次补报被拒绝, 账户与成本均未变动"
                        ),
                        "required_original_lot_ids": required_ids,
                        "submitted_original_lot_ids": sorted(submitted),
                        "missing_original_lot_ids": missing_ids,
                        "duplicate_lot_ids": sorted(set(duplicate_keys)),
                        "unknown_lot_ids": sorted(set(unknown_keys)),
                    },
                )

            canonical_payload = _canonical_voucher(
                [{"lot_id": lid, "cost_cents": cost} for lid, cost in submitted.items()]
            )
            digest = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()

            voucher = conn.execute(
                "SELECT * FROM transfer_cost_vouchers WHERE transfer_id = ?", (transfer_id,)
            ).fetchone()
            if voucher is not None:
                if voucher["payload_hash"] == digest:
                    # 同样的凭证重送: 返回原结果
                    result = json.loads(voucher["result_json"])
                    result["replay"] = True
                    result["message"] = "相同成本凭证重送: 返回首次核定的原结果, 未重复处理"
                    return result
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "COST_VOUCHER_CHANGED",
                        "message": (
                            f"转仓单 {transfer_id} 的成本凭证已报齐并整单生效; "
                            "相同凭证重送返回原结果, 改值重报被退回, 账目未变动"
                        ),
                        "transfer_id": transfer_id,
                        "accepted_payload": json.loads(voucher["payload_json"]),
                        "submitted_payload": json.loads(canonical_payload),
                    },
                )
            if t["cost_status"] == TC_CONFIRMED:
                # 旧卷迁移的已签收单(无凭证记录)或签收时直接 VERIFIED 的单
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "COST_ALREADY_CONFIRMED",
                        "message": (
                            f"转仓单 {transfer_id} 的原有成本已视为核定(旧卷续用或签收时已核),"
                            " 不接受补报或改值重报"
                        ),
                        "transfer_id": transfer_id,
                    },
                )

            # 报齐且首次: 同一事务内把全部实收批次按核定成本列账, 整单生效
            now = _now()
            applied = []
            for row in received:
                original_id = row["original_lot_id"]
                new_cost = submitted[original_id]
                received_lot_id = row["received_lot_id"]
                conn.execute(
                    "UPDATE lots SET cost_cents = ?, cost_status = ?, cost_verified_at = ?"
                    " WHERE id = ?",
                    (new_cost, COST_VERIFIED, now, received_lot_id),
                )
                applied.append(
                    {
                        "lot_id": original_id,
                        "received_lot_id": received_lot_id,
                        "buy_date": row["buy_date"],
                        "batch_no": row["batch_no"],
                        "qty_received": row["qty_received"],
                        "carried_cost_cents": row["carried_cost_cents"],
                        "reported_cost_cents": new_cost,
                        "cost_changed": new_cost != row["carried_cost_cents"],
                    }
                )
            conn.execute(
                "UPDATE transfers SET cost_status = ?, cost_confirmed_at = ? WHERE id = ?",
                (TC_CONFIRMED, now, transfer_id),
            )
            result = {
                "transfer_id": transfer_id,
                "status": t["status"],
                "cost_status": TC_CONFIRMED,
                "effective": True,
                "cost_confirmed_at": now,
                "applied": applied,
                "transfer": _transfer_view(conn, transfer_id),
                "message": (
                    "实收批次恰好报齐, 整单成本核定生效; 剩余股份已按核定成本列账;"
                    " 既有卖出回执仍保留卖出入账当时的成本"
                ),
            }
            conn.execute(
                "INSERT INTO transfer_cost_vouchers"
                " (transfer_id, payload_hash, payload_json, result_json, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    transfer_id,
                    digest,
                    canonical_payload,
                    json.dumps(result, ensure_ascii=False),
                    now,
                ),
            )
            return result

    @app.get(
        "/transfers/{transfer_id}/costs",
        summary="查询转仓单成本凭证与核定状态(含应报的原批次主键清单)",
    )
    def get_costs(transfer_id: int):
        with closing(store.connect()) as conn:
            t = conn.execute("SELECT * FROM transfers WHERE id = ?", (transfer_id,)).fetchone()
            if t is None:
                raise HTTPException(404, f"转仓单 {transfer_id} 不存在")
            view = _transfer_view(conn, transfer_id)
            voucher = conn.execute(
                "SELECT payload_json, created_at FROM transfer_cost_vouchers WHERE transfer_id = ?",
                (transfer_id,),
            ).fetchone()
            return {
                "transfer_id": transfer_id,
                "status": t["status"],
                "cost_status": t["cost_status"],
                "cost_confirmed_at": t["cost_confirmed_at"],
                "required_original_lot_ids": [
                    line["lot_id"] for line in view["lines"] if (line["qty_received"] or 0) > 0
                ],
                "voucher": json.loads(voucher["payload_json"]) if voucher else None,
                "voucher_received_at": voucher["created_at"] if voucher else None,
                "lines": view["lines"],
            }

    return app


app = create_app()
