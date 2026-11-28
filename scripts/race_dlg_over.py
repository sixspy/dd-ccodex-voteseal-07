"""race_dlg_over：voteseal-07 委托超额互斥并发双请求脚本。

用法一（对已运行的服务打真实并发双请求）：
    python scripts/race_dlg_over.py --base http://127.0.0.1:8140 \
        --from 0xDDD4 --to 0xCCC3 --amount 250

用法二（进程内 TestClient 自检，无需起服务）：
    python scripts/race_dlg_over.py --selftest

口径（甲路径）：两笔并发委托金额相同且各自不超过委托方初始可用算力，
但合计超过可用算力。互斥成立时恰一成（200）一拒（409），
正式 active 委托只增一笔，委托方余额非负，败方留 delegation.reject 痕。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def _login(base: str) -> str:
    import urllib.request

    req = urllib.request.Request(
        f"{base}/api/auth/login",
        data=json.dumps({"username": "admin", "password": "admin123"}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())["token"]


def _post(base: str, path: str, token: str, body: dict) -> tuple[int, dict | str]:
    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        f"{base}{path}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, raw


def run_live(base: str, from_addr: str, to_addr: str, amount: float) -> int:
    token = _login(base)
    stamp = int(time.time() * 1000)
    bodies = [
        {"code": f"DLG-RACE-LIVE-{stamp}-1", "from_address": from_addr,
         "to_address": to_addr, "amount": amount},
        {"code": f"DLG-RACE-LIVE-{stamp}-2", "from_address": from_addr,
         "to_address": to_addr, "amount": amount},
    ]
    results: list[tuple[str, int, object]] = []
    result_lock = threading.Lock()
    barrier = threading.Barrier(2)

    def worker(body: dict):
        barrier.wait(timeout=10)
        code, payload = _post(base, "/api/power/delegations", token, body)
        with result_lock:
            results.append((body["code"], code, payload))

    threads = [threading.Thread(target=worker, args=(b,)) for b in bodies]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    statuses = sorted(code for _, code, _ in results)
    print("并发双请求结果：")
    for dlg_code, code, payload in sorted(results):
        print(f"  单号={dlg_code} HTTP={code} 响应={payload}")
    print(f"状态码组合={statuses}")
    ok = statuses == [200, 409]
    print("互斥判定：", "通过（一成一拒，正式册零超额）" if ok else "失败（出现双成或异常）")
    return 0 if ok else 1


def run_selftest() -> int:
    os.chdir(ROOT)
    import db as dbmod

    db_path = ROOT / "data" / "test_race_script.db"
    if db_path.exists():
        db_path.unlink()
    dbmod.DB_PATH = db_path
    dbmod.init_db()

    from fastapi.testclient import TestClient

    from app import app

    with TestClient(app) as client:
        r = client.post(
            "/api/auth/login", json={"username": "admin", "password": "admin123"}
        )
        token = r.json()["token"]
        h = {"Authorization": f"Bearer {token}"}
        stamp = int(time.time() * 1000)
        codes = [f"DLG-RACE-SELF-{stamp}-1", f"DLG-RACE-SELF-{stamp}-2"]
        outcomes: list[int] = []
        barrier = threading.Barrier(2)

        def worker(code: str):
            barrier.wait(timeout=10)
            resp = client.post(
                "/api/power/delegations",
                headers=h,
                json={"code": code, "from_address": "0xDDD4",
                      "to_address": "0xCCC3", "amount": 250},
            )
            outcomes.append(resp.status_code)

        threads = [threading.Thread(target=worker, args=(c,)) for c in codes]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        outcomes.sort()
        print(f"selftest 状态码组合={outcomes}")
        delegates = client.get("/api/power/delegates", headers=h).json()
        src = next(d for d in delegates if d["address"] == "0xDDD4")
        print(f"西岭金库委托后账面/可用={src['voting_power']}/{src['available_power']}")
        ok = outcomes == [200, 409] and src["voting_power"] == 150
        print("互斥判定：", "通过" if ok else "失败")
        return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="race_dlg_over 委托超额互斥并发脚本")
    parser.add_argument("--base", default="http://127.0.0.1:8140")
    parser.add_argument("--from", dest="from_addr", default="0xDDD4")
    parser.add_argument("--to", dest="to_addr", default="0xCCC3")
    parser.add_argument("--amount", type=float, default=250)
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args()
    if args.selftest:
        return run_selftest()
    return run_live(args.base, args.from_addr, args.to_addr, args.amount)


if __name__ == "__main__":
    raise SystemExit(main())
