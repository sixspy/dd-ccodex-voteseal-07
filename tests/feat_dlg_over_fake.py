"""法定庚签 · voteseal-07 红测乙：委托算力页不得把影子超额当成已合规的假绿。

口径择甲：系统不存在影子委托草案，超额意图必须整笔拒写。
页面必须同栏并列「可用算力 / 超额额度」双栏并显式拒写提示，
禁止仅改页角标徽章式的假绿。快照总算力不得被负余额污染。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "test_over_fake.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from app import app  # noqa: E402

pytestmark = pytest.mark.法定庚签

SRC = "0xDDD4"
DST = "0xCCC3"

POWER_VIEW = ROOT / "frontend" / "js" / "views" / "power_view.js"
SNAP_VIEW = ROOT / "frontend" / "js" / "views" / "snapshots_view.js"
INDEX_HTML = ROOT / "frontend" / "index.html"


@pytest.fixture(scope="module")
def client():
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _h(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_delegates_payload_carries_available_power(client):
    """委托算力页数据源须正式/在途联查：返回可用算力双栏，而非只给账面 voting_power。"""
    h = _h(client)
    rows = client.get("/api/power/delegates", headers=h).json()
    src = next(d for d in rows if d["address"] == SRC)
    assert "available_power" in src, "缺少可用算力栏，页面无法识别超额意图"
    assert src["available_power"] == src["voting_power"]
    # 建立一笔在途委托后，可用算力须等于账面减去在途 active 委托额
    code = f"DLG-FAKE-1-{int(time.time() * 1000)}"
    r = client.post(
        "/api/power/delegations",
        headers=h,
        json={"code": code, "from_address": SRC, "to_address": DST, "amount": 250},
    )
    assert r.status_code == 200, r.text
    rows = client.get("/api/power/delegates", headers=h).json()
    src = next(d for d in rows if d["address"] == SRC)
    assert src["voting_power"] == 150
    assert src["available_power"] == 150
    client.post(f"/api/power/delegations/{code}/revoke", headers=h)


def test_over_limit_intention_leaves_no_green_record(client):
    """失败测乙：超额意图只允许收到 409 拒写，不得返回任何带成功/合规标记的委托行。"""
    h = _h(client)
    code = f"DLG-FAKE-2-{int(time.time() * 1000)}"
    r = client.post(
        "/api/power/delegations",
        headers=h,
        json={"code": code, "from_address": SRC, "to_address": DST, "amount": 9999},
    )
    assert r.status_code == 409, r.text
    delegates = client.get("/api/power/delegates", headers=h).json()
    assert all(d.get("code") != code for d in delegates)
    all_dlg = client.get("/api/power/delegations", headers=h).json()
    assert all(row["code"] != code for row in all_dlg)
    assert all(row["status"] != "active" or row["amount"] <= 400 for row in all_dlg)


def test_power_view_renders_dual_columns_and_reject_hint():
    """委托算力页必须双栏展示可用算力并内置超额拒写提示，禁止只改页角标徽章。"""
    text = POWER_VIEW.read_text(encoding="utf-8")
    assert "available_power" in text, "委托算力页缺少可用算力栏"
    assert "可用算力" in text, "委托算力页缺少可用算力中文栏位"
    assert "超额" in text, "委托算力页缺少超额拒写提示"


def test_snapshot_total_not_polluted_and_pages_wired(client):
    """快照服务联查正式册：负余额不得污染总算力；五个交付页保持可打开。"""
    h = _h(client)
    code = f"SNAP-FAKE-{int(time.time() * 1000)}"
    r = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": code, "council_id": 1, "block_label": "b-fake"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total_power"] > 0
    assert all(row["power"] >= 0 for row in body["rows"])
    # 五页交付：投票快照页、时间线页、总览页、议事会页、委托算力页
    assert SNAP_VIEW.exists()
    assert (ROOT / "frontend" / "js" / "views" / "history_view.js").exists()
    assert (ROOT / "frontend" / "js" / "views" / "dashboard_view.js").exists()
    assert (ROOT / "frontend" / "js" / "views" / "councils_view.js").exists()
    assert POWER_VIEW.exists()
    assert INDEX_HTML.exists()


def test_cross_service_reconciliation_after_rejection(client):
    """假绿跨服务安置联查：拒写后快照/审计/时间线/锁四服务口径一致、零污染。

    - 快照服务：草稿行总和等于 delegates 正式册总和，无负行；
    - 审计服务：拒写只留 delegation.reject，无 delegation.create；
    - 历史服务（时间线）：能检索到该 reject 事件，且不混入成功委托；
    - 锁服务：事务结束无悬挂资源锁。
    """
    h = _h(client)
    over_code = f"DLG-XS-{int(time.time() * 1000)}"
    r = client.post(
        "/api/power/delegations",
        headers=h,
        json={"code": over_code, "from_address": SRC, "to_address": DST, "amount": 9999},
    )
    assert r.status_code == 409, r.text

    # 审计服务：成功/拒绝分写，败方不得标成功
    audits = client.get("/api/audit?limit=500", headers=h).json()
    reject_hits = [a for a in audits if a["action"] == "delegation.reject" and a["target"] == over_code]
    success_hits = [a for a in audits if a["action"] == "delegation.create" and a["target"] == over_code]
    assert len(reject_hits) == 1
    assert success_hits == []
    assert "超额" in reject_hits[0]["detail"]

    # 历史服务：时间线包含该 reject，且无同单号成功事件
    timeline = client.get("/api/history/timeline?limit=200", headers=h).json()
    tl_reject = [t for t in timeline if t["kind"] == "audit" and t["action"] == "delegation.reject" and t["target"] == over_code]
    assert len(tl_reject) == 1

    # 快照服务：新草稿总和与正式 delegates 的 active 总和对账一致、无负行
    # （快照服务既定口径只冻结 status='active' 地址，inactive 不计入）
    delegates = client.get("/api/power/delegates", headers=h).json()
    book_total = sum(d["voting_power"] for d in delegates if d["status"] == "active")
    snap = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": f"SNAP-XS-{int(time.time() * 1000)}", "council_id": 1, "block_label": "b-xs"},
    ).json()
    assert snap["total_power"] == book_total
    assert sum(row["power"] for row in snap["rows"]) == book_total
    assert all(row["power"] >= 0 for row in snap["rows"])

    # 锁服务：无悬挂
    locks = client.get("/api/locks", headers=h).json()
    assert all(row["resource_key"] != f"delegation:{SRC}" for row in locks)
