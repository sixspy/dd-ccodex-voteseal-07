"""法定庚签 · voteseal-07 红测甲：超额委托整笔拒写，正式委托册零增。

复现链起笔：当前实现仅比对单笔金额与当前 voting_power，
拆单委托可打穿可用算力，源地址算力被写成负数。
本测试固定甲路径口径——超限即 409，正式 active 委托零增、余额不得为负。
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

dbmod.DB_PATH = ROOT / "data" / "test_over_write.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from app import app  # noqa: E402

pytestmark = pytest.mark.法定庚签

SRC = "0xDDD4"  # 西岭金库，种子可用算力 400
DST = "0xCCC3"  # 南苑金库，种子可用算力 600


@pytest.fixture(scope="module")
def client():
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _h(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _power(client, address):
    h = _h(client)
    rows = client.get("/api/power/delegates", headers=h).json()
    return next(d["voting_power"] for d in rows if d["address"] == address)


def _active_count(client, code):
    h = _h(client)
    rows = client.get("/api/power/delegations", headers=h).json()
    return sum(1 for r in rows if r["code"] == code and r["status"] == "active")


def test_single_over_limit_is_rejected_with_zero_growth(client):
    """失败测甲：单笔超额不得写入正式 active 委托，源余额保持不变且非负。"""
    h = _h(client)
    before = _power(client, SRC)
    assert before == 400
    code = f"DLG-OVER-A-{int(time.time() * 1000)}"
    r = client.post(
        "/api/power/delegations",
        headers=h,
        json={"code": code, "from_address": SRC, "to_address": DST, "amount": before + 100},
    )
    assert r.status_code == 409, r.text
    # 正式委托册零增：被拒单号不得出现 active 行
    assert _active_count(client, code) == 0
    # 源地址算力不得被扣减，更不得为负
    after = _power(client, SRC)
    assert after == before
    assert after >= 0


def test_split_orders_cannot_punch_through_available_power(client):
    """拆单超额：首单划转后可用算力下降，第二单超过当前可用算力必须整笔拒写。

    西岭金库初始可用 400。首单 300 成立后账面可用降为 100，
    第二单 300 超过当前可用算力，须 409 且正式委托册零增；
    已成立的首单不受影响，撤销后余额全额回正。
    """
    h = _h(client)
    before = _power(client, SRC)
    first = f"DLG-OVER-B1-{int(time.time() * 1000)}"
    second = f"DLG-OVER-B2-{int(time.time() * 1000)}"
    r1 = client.post(
        "/api/power/delegations",
        headers=h,
        json={"code": first, "from_address": SRC, "to_address": DST, "amount": 300},
    )
    assert r1.status_code == 200, r1.text
    # 当前可用仅剩 100，再委 300 必须整笔拒写
    r2 = client.post(
        "/api/power/delegations",
        headers=h,
        json={"code": second, "from_address": SRC, "to_address": DST, "amount": 300},
    )
    assert r2.status_code == 409, r2.text
    assert _active_count(client, second) == 0
    after = _power(client, SRC)
    assert after == before - 300
    assert after >= 0
    # 收工还原：撤销首单，余额回正
    client.post(f"/api/power/delegations/{first}/revoke", headers=h)
    assert _power(client, SRC) == before


def test_no_negative_balance_anywhere_after_rejection(client):
    """全库任何委托人算力都不得出现负值（快照失真的根因必须封死）。"""
    h = _h(client)
    rows = client.get("/api/power/delegates", headers=h).json()
    negatives = [d for d in rows if d["voting_power"] < 0]
    assert negatives == []
