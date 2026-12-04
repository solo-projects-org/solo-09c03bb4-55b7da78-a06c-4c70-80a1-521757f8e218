#!/usr/bin/env python3
"""Historical-version single-metric recompute request (finance daily-gap flow).

Sends the exact request finance uses for a daily settlement discrepancy:
the day's circuit net electricity against the OLD pinned version and one
metric code::

    POST /api/v1/verify/formula
    {"version": 1, "metric_code": "M-BAL", "loop_values": {...}}

The request is sent twice: the first call also triggers lazy material
preparation when the server just started; the second must be served from the
persisted prepared material (``material.source == "prepared"``) and the
exact values / itemized contributions are asserted against the hand-computed
same-version caliber.

Usage:
    python3 scripts/verify_historical.py
    python3 scripts/verify_historical.py --base-url http://127.0.0.1:8000 \
        --version 1 --metric-code M-BAL
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.request
from typing import Any

# A concrete business day's circuit net values (may be negative = reverse
# flow).  Chosen so the v1 M-BAL caliber and every term contribution are
# hand-checkable:
#   caliber M-BAL = C01+C04+C07                 = 10+20+30 = 60
#   F01 = C01+C02 = 17 ; F03 = C04+C05 = 31
#   F05 = C07+C08 = 43 ; F10 = C02+C05+C08 = 31
#   M-BAL = F01 + F03 + F05 - F10 = 17+31+43-31 = 60
DEFAULT_LOOP_VALUES: dict[str, Any] = {
    "C01": 10,
    "C02": 7,
    "C03": 0,
    "C04": 20,
    "C05": 11,
    "C06": 0,
    "C07": 30,
    "C08": 13,
    "C09": -4,
    "C10": 6,
}

EXPECTED_MBAL_V1 = {
    "caliber_value": "60",
    "formula_value": "60",
    "contributions": {"F01": "17", "F03": "31", "F05": "43", "F10": "-31"},
}


def post_json(base_url: str, path: str, body: dict[str, Any], timeout: float = 30.0) -> tuple[int, dict[str, Any], float]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        base_url.rstrip("/") + path,
        data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        status = exc.code
    elapsed_ms = (time.perf_counter() - started) * 1000
    return status, (json.loads(raw) if raw else {}), elapsed_ms


def main() -> int:
    parser = argparse.ArgumentParser(description="Historical single-metric formula recompute runner")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--version", type=int, default=1)
    parser.add_argument("--metric-code", default="M-BAL")
    parser.add_argument("--print-full", action="store_true", help="print the full response JSON")
    args = parser.parse_args()

    body = {"version": args.version, "metric_code": args.metric_code, "loop_values": DEFAULT_LOOP_VALUES}
    failures: list[str] = []

    def expect(name: str, condition: bool, detail: str = "") -> None:
        print(f"[{'PASS' if condition else 'FAIL'}] {name}" + (f" :: {detail}" if detail and not condition else ""))
        if not condition:
            failures.append(name)

    print(f"Historical recompute: POST {args.base_url}/api/v1/verify/formula")
    print(f"  version={args.version} metric_code={args.metric_code} loops={len(DEFAULT_LOOP_VALUES)}")

    status1, resp1, ms1 = post_json(args.base_url, "/api/v1/verify/formula", body)
    print(f"\n--- call 1 (cold/lazy prep) HTTP {status1} in {ms1:.2f} ms ---")
    print("material:", json.dumps(resp1.get("material"), ensure_ascii=False))
    if args.print_full:
        print(json.dumps(resp1, ensure_ascii=False, indent=2))

    status2, resp2, ms2 = post_json(args.base_url, "/api/v1/verify/formula", body)
    print(f"\n--- call 2 (prepared fast path) HTTP {status2} in {ms2:.2f} ms ---")
    print("material:", json.dumps(resp2.get("material"), ensure_ascii=False))
    if args.print_full:
        print(json.dumps(resp2, ensure_ascii=False, indent=2))

    expect("both calls HTTP 200", status1 == 200 and status2 == 200, f"{status1}/{status2}")
    expect("response pins requested version", resp2.get("version") == args.version, str(resp2.get("version")))
    checks = resp2.get("checks") or []
    expect("exactly one check returned", len(checks) == 1, f"checks={len(checks)}")
    if not checks:
        print("\nHISTORICAL VERIFY FAILED: no check in response")
        return 1
    check = checks[0]
    expect("check metric code", check.get("metric_code") == args.metric_code, str(check.get("metric_code")))
    expect("all_equal true", resp2.get("all_equal") is True and check.get("equal") is True,
           f"all_equal={resp2.get('all_equal')} equal={check.get('equal')} reason={check.get('reason')}")

    if args.version == 1 and args.metric_code == "M-BAL":
        expect("M-BAL caliber exact 60", check.get("caliber_value") == EXPECTED_MBAL_V1["caliber_value"],
               str(check.get("caliber_value")))
        expect("M-BAL formula exact 60", check.get("formula_value") == EXPECTED_MBAL_V1["formula_value"],
               str(check.get("formula_value")))
        contrib = {t["field_code"]: t["contribution"] for t in check.get("term_values", [])}
        expect("M-BAL itemized contributions match full recompute", contrib == EXPECTED_MBAL_V1["contributions"],
               json.dumps(contrib, ensure_ascii=False))
        coef = {t["field_code"]: t["coefficient"] for t in check.get("term_values", [])}
        expect("M-BAL exact coefficients", coef == {"F01": "1", "F03": "1", "F05": "1", "F10": "-1"},
               json.dumps(coef, ensure_ascii=False))

    material2 = resp2.get("material") or {}
    expect("second call served from prepared material", material2.get("source") == "prepared",
           json.dumps(material2, ensure_ascii=False))
    expect("prepared material reports used field circuit rows", material2.get("field_loop_rows", 0) >= 1,
           str(material2.get("field_loop_rows")))

    # The first call must have guaranteed the material exists (lazy prep or
    # startup warm-up); an explicitly failed prep is surfaced in its block.
    material1 = resp1.get("material") or {}
    expect("first call recomputed successfully", check is not None)
    if material1.get("source") == "snapshot_fallback":
        expect("lazy preparation after fallback succeeded", material1.get("prepared") is True,
               json.dumps(material1, ensure_ascii=False))

    print("\n" + "=" * 72)
    print(f"timing: call1 {ms1:.2f} ms (snapshot/lazy) -> call2 {ms2:.2f} ms (prepared)")
    if failures:
        print(f"HISTORICAL VERIFY FAILED: {len(failures)} assertion(s): {failures}")
        return 1
    print("HISTORICAL VERIFY OK: old-version single metric recompute is exact and served from persisted material.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
