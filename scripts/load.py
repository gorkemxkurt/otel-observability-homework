#!/usr/bin/env python3
"""Simple traffic generator for the Orders API (standard library only).

Usage:
    python3 scripts/load.py                       # http://localhost:8010, 4 workers, runs forever
    python3 scripts/load.py --duration 120 --workers 8
    BASE_URL=http://app:8000 python3 load.py      # from inside compose
"""
import argparse
import json
import os
import random
import threading
import time
import urllib.error
import urllib.request
from collections import Counter

# (weight, method, function that builds the path, function that builds the body)
SCENARIOS = [
    (30, "GET", lambda: "/products", None),
    (35, "POST", lambda: "/orders", lambda: {"product_id": random.randint(1, 6), "quantity": random.randint(1, 3)}),
    (15, "GET", lambda: "/orders", None),
    (10, "GET", lambda: f"/orders/{random.randint(1, 400)}", None),
    (6, "GET", lambda: "/slow", None),
    (4, "GET", lambda: "/error", None),
]
WEIGHTS = [s[0] for s in SCENARIOS]

stats: Counter = Counter()
lock = threading.Lock()


def one_request(base: str) -> None:
    _, method, path_fn, body_fn = random.choices(SCENARIOS, weights=WEIGHTS)[0]
    data = json.dumps(body_fn()).encode() if body_fn else None
    req = urllib.request.Request(base + path_fn(), data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            code = resp.status
    except urllib.error.HTTPError as e:
        code = e.code
    except Exception:  # noqa: BLE001 - connection errors
        code = "conn_err"
    with lock:
        stats[code] += 1


def worker(base: str, stop_at: float, rps: float) -> None:
    while time.time() < stop_at:
        one_request(base)
        time.sleep(random.expovariate(rps))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--base-url", default=os.getenv("BASE_URL", "http://localhost:8010"))
    p.add_argument("--workers", type=int, default=int(os.getenv("WORKERS", "4")))
    p.add_argument("--rps", type=float, default=float(os.getenv("RPS_PER_WORKER", "2")),
                   help="average requests/s per worker")
    p.add_argument("--duration", type=int, default=int(os.getenv("DURATION", "0")), help="seconds, 0 = run forever")
    a = p.parse_args()

    stop_at = time.time() + a.duration if a.duration else float("inf")
    print(f"Starting load -> {a.base_url} ({a.workers} workers, ~{a.workers * a.rps:.0f} req/s)", flush=True)
    for _ in range(a.workers):
        threading.Thread(target=worker, args=(a.base_url, stop_at, a.rps), daemon=True).start()
    try:
        while time.time() < stop_at:
            time.sleep(10)
            with lock:
                print("status codes:", dict(stats), flush=True)
    except KeyboardInterrupt:
        pass
    print("done:", dict(stats))


if __name__ == "__main__":
    main()
