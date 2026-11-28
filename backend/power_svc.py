"""委托算力。

voteseal-07 委托算力超额拒写案（甲路径：整笔拒写，正式册零增）：
- 新建委托金额不得大于委托方当前可用算力，超限整笔拒写（409），
  正式 delegates/delegations 册零增、零成功审计痕，仅留 delegation.reject；
- 三层互斥封死并发双成 / 负余额：
  1) 进程内按委托方地址的 threading.RLock，同进程同委托方请求串行；
  2) BEGIN IMMEDIATE 立即取得写锁，跨连接/跨进程写事务串行；
  3) 条件原子扣减 UPDATE ... WHERE voting_power >= ?，余额不足 rowcount=0，
     整事务回滚拒写——负余额在数据库层不可能发生；
- 不引入影子委托草案，拒绝与成功分册留痕。
"""
from __future__ import annotations

import sqlite3
import threading
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list
from locks import release, try_acquire

router = APIRouter(prefix="/api/power", tags=["power"])


class DelegateIn(BaseModel):
    address: str
    display_name: str
    voting_power: float = Field(gt=0)
    note: str = ""


class DelegationIn(BaseModel):
    code: str
    from_address: str
    to_address: str
    amount: float = Field(gt=0)
    note: str = ""


# 进程内同委托方串行锁（可重入），避免同进程线程在 BEGIN IMMEDIATE 上空等忙等
_power_locks: dict[str, threading.RLock] = {}
_power_locks_guard = threading.Lock()


def _power_lock(address: str) -> threading.RLock:
    with _power_locks_guard:
        lk = _power_locks.get(address)
        if lk is None:
            lk = threading.RLock()
            _power_locks[address] = lk
        return lk


def _delegates_with_available(conn) -> list[dict]:
    """正式册联查：可用算力 = 当前账面 voting_power（委托即划转，余额即可用）。

    另附在途 active 委托总额供页面双栏核对；任何行 available_power 不得为负。
    """
    rows = rows_to_list(
        conn.execute("SELECT * FROM delegates ORDER BY voting_power DESC").fetchall()
    )
    outbound = {
        r["from_address"]: float(r["locked"] or 0)
        for r in conn.execute(
            "SELECT from_address, SUM(amount) AS locked FROM delegations "
            "WHERE status='active' GROUP BY from_address"
        ).fetchall()
    }
    for d in rows:
        d["outbound_active"] = outbound.get(d["address"], 0.0)
        # 委托即时划转后，剩余账面即该地址当前可再委托的可用算力
        d["available_power"] = max(0.0, float(d["voting_power"]))
    return rows


@router.get("/delegates")
def list_delegates(user=Depends(current_user)):
    with connect() as conn:
        return _delegates_with_available(conn)


@router.post("/delegates")
def upsert_delegate(body: DelegateIn, user=Depends(require_roles("admin"))):
    with connect() as conn:
        existing = conn.execute(
            "SELECT * FROM delegates WHERE address=?", (body.address,)
        ).fetchone()
        now = time.time()
        if existing:
            conn.execute(
                "UPDATE delegates SET display_name=?, voting_power=?, status='active', note=? WHERE id=?",
                (body.display_name, body.voting_power, body.note, existing["id"]),
            )
            audit(conn, user["username"], "delegate.update", body.address, str(body.voting_power))
        else:
            conn.execute(
                "INSERT INTO delegates(address,display_name,voting_power,status,joined_at,note) "
                "VALUES(?,?,?,?,?,?)",
                (body.address, body.display_name, body.voting_power, "active", now, body.note),
            )
            audit(conn, user["username"], "delegate.create", body.address, str(body.voting_power))
        conn.commit()
        return row_to_dict(
            conn.execute("SELECT * FROM delegates WHERE address=?", (body.address,)).fetchone()
        )


@router.get("/delegations")
def list_delegations(user=Depends(current_user)):
    with connect() as conn:
        return rows_to_list(conn.execute("SELECT * FROM delegations ORDER BY id DESC").fetchall())


def _reject_in_new_tx(body: DelegationIn, username: str, detail: str) -> None:
    """整笔拒写后在独立事务留 delegation.reject 痕（正式册零增）。"""
    conn = connect()
    try:
        audit(conn, username, "delegation.reject", body.code, detail)
        conn.commit()
    finally:
        conn.close()


@router.post("/delegations")
def create_delegation(body: DelegationIn, user=Depends(require_roles("admin", "delegate"))):
    lock_key = f"delegation:{body.from_address}"
    username = user["username"]

    # 第一层：同进程同委托方串行
    with _power_lock(body.from_address):
        conn = connect()
        # 手动事务，配合 BEGIN IMMEDIATE 精确控制提交/回滚
        conn.isolation_level = None
        try:
            try:
                # 第二层：立即取写锁，跨连接/跨进程写事务串行，消除 TOCTOU 窗口
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError:
                _reject_in_new_tx(
                    body, username,
                    f"争用拒写:委托方={body.from_address} 金额={body.amount} 写锁忙",
                )
                raise HTTPException(409, "委托算力争用中，互斥拒写")

            try:
                # 争用痕：资源锁（同事务，结束即释放，不悬挂）
                if not try_acquire(conn, lock_key, username, "delegation-over-guard"):
                    holder = conn.execute(
                        "SELECT holder FROM resource_locks WHERE resource_key=?", (lock_key,)
                    ).fetchone()
                    holder_name = holder["holder"] if holder else "other"
                    audit(
                        conn, username, "delegation.reject", body.code,
                        f"争用拒写:委托方={body.from_address} 金额={body.amount} 持锁={holder_name}",
                    )
                    conn.execute("COMMIT")
                    raise HTTPException(409, "委托算力争用中，互斥拒写")

                src = conn.execute(
                    "SELECT * FROM delegates WHERE address=?", (body.from_address,)
                ).fetchone()
                if not src or src["status"] != "active":
                    audit(conn, username, "delegation.reject", body.code,
                          f"委托方不可用:{body.from_address}")
                    release(conn, lock_key, username)
                    conn.execute("COMMIT")
                    raise HTTPException(404, "委托方不存在或已停用")
                if conn.execute(
                    "SELECT 1 FROM delegations WHERE code=?", (body.code,)
                ).fetchone():
                    audit(conn, username, "delegation.reject", body.code, "单号重复拒写")
                    release(conn, lock_key, username)
                    conn.execute("COMMIT")
                    raise HTTPException(409, "委托单号已存在")
                dst = conn.execute(
                    "SELECT * FROM delegates WHERE address=?", (body.to_address,)
                ).fetchone()
                if not dst:
                    audit(conn, username, "delegation.reject", body.code,
                          f"接收方未登记:{body.to_address}")
                    release(conn, lock_key, username)
                    conn.execute("COMMIT")
                    raise HTTPException(404, "接收方地址未登记")

                available = float(src["voting_power"])
                if body.amount > available:
                    over = float(body.amount) - available
                    audit(
                        conn, username, "delegation.reject", body.code,
                        f"超额拒写:可用算力={available} 委托金额={body.amount} 超额额度={over}",
                    )
                    release(conn, lock_key, username)
                    conn.execute("COMMIT")
                    raise HTTPException(
                        409,
                        f"委托数量超过可用算力：可用={available} 申报={body.amount} 超额={over}",
                    )

                # 第三层：条件原子扣减。余额不足时 rowcount=0，结构性封死负余额。
                cur = conn.execute(
                    "UPDATE delegates SET voting_power=voting_power-? "
                    "WHERE id=? AND voting_power>=?",
                    (body.amount, src["id"], body.amount),
                )
                if cur.rowcount != 1:
                    audit(
                        conn, username, "delegation.reject", body.code,
                        f"原子扣减拒写:可用算力={available} 委托金额={body.amount}",
                    )
                    release(conn, lock_key, username)
                    conn.execute("COMMIT")
                    raise HTTPException(409, "委托后可用算力不得为负，整笔拒写")

                conn.execute(
                    "UPDATE delegates SET voting_power=voting_power+? WHERE id=?",
                    (body.amount, dst["id"]),
                )
                conn.execute(
                    "INSERT INTO delegations(code,from_address,to_address,amount,status,created_at,note) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (body.code, body.from_address, body.to_address, body.amount,
                     "active", time.time(), body.note),
                )
                audit(conn, username, "delegation.create", body.code, f"{body.amount}")
                release(conn, lock_key, username)
                conn.execute("COMMIT")

                result = conn.execute(
                    "SELECT * FROM delegations WHERE code=?", (body.code,)
                ).fetchone()
                return row_to_dict(result)
            except HTTPException:
                # 已在各分支自行 COMMIT（仅落拒写痕），此处不回滚
                raise
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()


@router.post("/delegations/{code}/revoke")
def revoke_delegation(code: str, user=Depends(require_roles("admin", "delegate"))):
    with connect() as conn:
        row = conn.execute("SELECT * FROM delegations WHERE code=?", (code,)).fetchone()
        if not row:
            raise HTTPException(404, "委托单不存在")
        if row["status"] != "active":
            raise HTTPException(409, "委托单不可撤销")
        src = conn.execute(
            "SELECT * FROM delegates WHERE address=?", (row["from_address"],)
        ).fetchone()
        dst = conn.execute(
            "SELECT * FROM delegates WHERE address=?", (row["to_address"],)
        ).fetchone()
        if not src or not dst:
            raise HTTPException(409, "委托地址缺失")
        if dst["voting_power"] < row["amount"]:
            raise HTTPException(409, "接收方算力不足以回退")
        conn.execute(
            "UPDATE delegates SET voting_power=voting_power-? WHERE id=?",
            (row["amount"], dst["id"]),
        )
        conn.execute(
            "UPDATE delegates SET voting_power=voting_power+? WHERE id=?",
            (row["amount"], src["id"]),
        )
        conn.execute("UPDATE delegations SET status='revoked' WHERE id=?", (row["id"],))
        audit(conn, user["username"], "delegation.revoke", code, "撤销委托")
        conn.commit()
        return row_to_dict(
            conn.execute("SELECT * FROM delegations WHERE code=?", (code,)).fetchone()
        )
