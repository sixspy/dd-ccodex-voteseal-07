"""资源争用锁。"""
from __future__ import annotations

import sqlite3
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user
from db import audit, connect, row_to_dict, rows_to_list

router = APIRouter(prefix="/api/locks", tags=["locks"])


class LockBody(BaseModel):
    resource_key: str
    reason: str = ""


def try_acquire(conn, resource_key: str, holder: str, reason: str = "") -> bool:
    """争用安全的加锁：同 resource_key 并发只允许一个持有者。

    SELECT-then-INSERT 在真并发下会撞 resource_key 的 UNIQUE 约束，
    此处把 UNIQUE 冲突与写锁忙统一判为「资源被他人持有」，返回 False，
    由调用方回 409，绝不让 IntegrityError 冒泡成 500。
    """
    existing = conn.execute(
        "SELECT * FROM resource_locks WHERE resource_key=?", (resource_key,)
    ).fetchone()
    if existing:
        return existing["holder"] == holder
    try:
        conn.execute(
            "INSERT INTO resource_locks(resource_key,holder,reason,created_at) VALUES(?,?,?,?)",
            (resource_key, holder, reason, time.time()),
        )
        return True
    except sqlite3.IntegrityError:
        # 另一连接已抢先插入同一 resource_key：争用败方
        row = conn.execute(
            "SELECT holder FROM resource_locks WHERE resource_key=?", (resource_key,)
        ).fetchone()
        return bool(row) and row["holder"] == holder
    except sqlite3.OperationalError:
        # 写锁忙（busy_timeout 内仍未取得）：按争用处理，调用方回 409
        return False


def release(conn, resource_key: str, holder: str | None = None) -> None:
    if holder:
        conn.execute(
            "DELETE FROM resource_locks WHERE resource_key=? AND holder=?",
            (resource_key, holder),
        )
    else:
        conn.execute("DELETE FROM resource_locks WHERE resource_key=?", (resource_key,))


@router.get("")
def list_locks(user=Depends(current_user)):
    with connect() as conn:
        return rows_to_list(conn.execute("SELECT * FROM resource_locks ORDER BY id DESC").fetchall())


@router.post("/acquire")
def acquire_lock(body: LockBody, user=Depends(current_user)):
    with connect() as conn:
        ok = try_acquire(conn, body.resource_key, user["username"], body.reason)
        if not ok:
            row = conn.execute(
                "SELECT * FROM resource_locks WHERE resource_key=?", (body.resource_key,)
            ).fetchone()
            raise HTTPException(409, f"资源已被占用：{row['holder']}")
        audit(conn, user["username"], "lock.acquire", body.resource_key, body.reason)
        conn.commit()
        return {"ok": True, "resource_key": body.resource_key}


@router.post("/release")
def release_lock(body: LockBody, user=Depends(current_user)):
    with connect() as conn:
        release(conn, body.resource_key, user["username"])
        audit(conn, user["username"], "lock.release", body.resource_key, body.reason)
        conn.commit()
        return {"ok": True}
