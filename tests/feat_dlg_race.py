"""法定庚签 · voteseal-07 争用红测：委托超额互斥，双请求无锁不得双成。

挂载点 race_dlg_over：两个并发委托请求在「余额检查后、扣减前」对齐屏障，
当前无资源锁的实现会双双通过检查并各写一笔正式 active 委托，
源地址算力被打成负数。修复后须互斥：一成一拒（409），
正式册仅增一笔、败方不得标成功、争用锁痕可查、最终余额非负。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "test_over_race.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

import power_svc  # noqa: E402
from app import app  # noqa: E402

pytestmark = pytest.mark.法定庚签

SRC = "0xDDD4"  # 种子算力 400
DST = "0xCCC3"
RACE_KEY = f"delegation:{SRC}"


@pytest.fixture(scope="module")
def client():
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _h(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_race_dlg_over_concurrent_requests_are_mutually_exclusive(client, monkeypatch):
    h = _h(client)
    # 每个委托各用独立单号，排除 UNIQUE(code) 干扰，纯粹暴露算力争用
    stamp = int(time.time() * 1000)
    codes = [f"DLG-RACE-{stamp}-1", f"DLG-RACE-{stamp}-2"]
    barrier = threading.Barrier(2)

    real_time = power_svc.time.time

    def synced_time():
        # 两个连接各自走到 INSERT 前的时间点时在此对齐，强制检查-扣减窗口重叠
        tid = threading.current_thread().name
        if tid.startswith("race-dlg"):
            try:
                barrier.wait(timeout=5)
            except threading.BrokenBarrierError:
                pass
        return real_time()

    monkeypatch.setattr(power_svc.time, "time", synced_time)

    outcomes: list[dict] = []
    errors: list[Exception] = []

    def worker(code: str, idx: int):
        try:
            r = client.post(
                "/api/power/delegations",
                headers=h,
                json={"code": code, "from_address": SRC, "to_address": DST, "amount": 250},
            )
            outcomes.append({"code": code, "status": r.status_code, "body": r.text})
        except Exception as exc:  # pragma: no cover - 仅兜底
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(codes[i], i), name=f"race-dlg-{i}")
        for i in range(2)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not errors, errors
    statuses = sorted(o["status"] for o in outcomes)
    # 互斥口径：恰一笔成功（200），败方 409 拒写，绝不允许双 200
    assert statuses == [200, 409], outcomes
    winner = next(o for o in outcomes if o["status"] == 200)
    loser = next(o for o in outcomes if o["status"] == 409)
    assert winner["code"] != loser["code"]

    # 正式委托册只增一笔 active
    rows = client.get("/api/power/delegations", headers=h).json()
    active = [r for r in rows if r["code"] in codes and r["status"] == "active"]
    assert len(active) == 1
    assert active[0]["code"] == winner["code"]

    # 源地址余额恰好扣减一次且不得为负
    delegates = client.get("/api/power/delegates", headers=h).json()
    src = next(d for d in delegates if d["address"] == SRC)
    assert src["voting_power"] == 150
    assert src["voting_power"] >= 0

    # 争用痕必有：拒写须留审计痕（delegation.reject），且资源锁不悬挂
    with dbmod.connect() as conn:
        dangling = conn.execute(
            "SELECT COUNT(*) c FROM resource_locks WHERE resource_key=?", (RACE_KEY,)
        ).fetchone()["c"]
        # 事务结束锁须释放，不悬挂
        assert dangling == 0
        audit_hits = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='delegation.create' AND target=?",
            (winner["code"],),
        ).fetchone()["c"]
        assert audit_hits == 1
        # 争用与取舍分写：败方留拒写痕，但不得标成功（无 delegation.create）
        reject_hits = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='delegation.reject' AND target=?",
            (loser["code"],),
        ).fetchone()["c"]
        assert reject_hits == 1
        loser_audit = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='delegation.create' AND target=?",
            (loser["code"],),
        ).fetchone()["c"]
        assert loser_audit == 0


@pytest.mark.parametrize("wave", range(3))
def test_n_way_contention_never_returns_500(client, wave):
    """N 路真并发压测（race_dlg_over 强化版）：争用只能 409，绝不允许 500。

    每轮新建独立委托人，可用算力 400；8 路各委 100（合计 800 > 400）。
    正确结果：恰 4 成（200）4 拒（409），余额归零不转负，无任何 5xx。
    """
    h = _h(client)
    stamp = int(time.time() * 1000)
    src = f"0xSTRESS{wave}{stamp % 100000:05d}"
    dst = "0xCCC3"
    upsert = client.post(
        "/api/power/delegates",
        headers=h,
        json={"address": src, "display_name": f"压测金库{wave}", "voting_power": 400},
    )
    assert upsert.status_code == 200, upsert.text

    codes = [f"DLG-STRESS-{stamp}-{wave}-{i}" for i in range(8)]
    statuses: list[int] = []
    statuses_lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker(code: str):
        barrier.wait(timeout=10)
        r = client.post(
            "/api/power/delegations",
            headers=h,
            json={"code": code, "from_address": src, "to_address": dst, "amount": 100},
        )
        with statuses_lock:
            statuses.append(r.status_code)

    threads = [threading.Thread(target=worker, args=(c,)) for c in codes]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    server_errors = [s for s in statuses if s >= 500]
    assert server_errors == [], f"争用出现 5xx：{statuses}"
    assert sorted(statuses) == [200, 200, 200, 200, 409, 409, 409, 409], statuses

    delegates = client.get("/api/power/delegates", headers=h).json()
    row = next(d for d in delegates if d["address"] == src)
    assert row["voting_power"] == 0
    assert row["available_power"] == 0
    assert row["voting_power"] >= 0

    with dbmod.connect() as conn:
        active = conn.execute(
            "SELECT COUNT(*) c FROM delegations WHERE from_address=? AND status='active'",
            (src,),
        ).fetchone()["c"]
        assert active == 4
        negatives = conn.execute(
            "SELECT COUNT(*) c FROM delegates WHERE voting_power < 0"
        ).fetchone()["c"]
        assert negatives == 0
        dangling = conn.execute(
            "SELECT COUNT(*) c FROM resource_locks WHERE resource_key=?",
            (f"delegation:{src}",),
        ).fetchone()["c"]
        assert dangling == 0
