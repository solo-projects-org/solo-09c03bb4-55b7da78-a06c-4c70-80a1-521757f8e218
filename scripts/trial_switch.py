#!/usr/bin/env python3
"""End-to-end HTTP trial walkthrough for the field-switching API.

Uses only the Python standard library so it can run anywhere a server is up.
It replays the complete demo narrative against ``--base-url``:

  0. reset demo catalog (only when ENABLE_DEMO_ADMIN=1 on the server)
  1. health + v1 supply list
  2. preview a timing-blocked batch {F01,F03}  -> M-PEAK blocked (late)
  3. submit that batch                          -> HTTP 409, version stays 1
  4. submit the good batch {F07,F08,F09,F11,F12} -> HTTP 201, version 2
  5. query the same-version supply list + formulas
  6. preview stopping F10                       -> M-TIE/M-BAL no formula
  7. pin v1 and list versions
  8. server-side random exact-equality check

Usage:
    python3 scripts/trial_switch.py                 # http://127.0.0.1:8000
    python3 scripts/trial_switch.py --base-url URL
"""

from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request
from typing import Any

GOOD_BATCH = ["F07", "F08", "F09", "F11", "F12"]
TIMING_BAD = ["F01", "F03"]
CRITICAL = ["F10"]
BIZ_DATE = "2026-12-03"


class Client:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def call(self, method: str, path: str, body: Any | None = None) -> tuple[int, Any]:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"raw": raw}


def print_json(title: str, payload: Any, max_chars: int = 2400) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False)
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n... (truncated, {len(text)} chars total)"
    print(f"\n----- {title} -----")
    print(text)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--no-reset", action="store_true", help="do not call the demo reset endpoint")
    args = parser.parse_args()

    cli = Client(args.base_url)
    failures: list[str] = []

    def expect(name: str, condition: bool, detail: str = "") -> None:
        print(f"[{'PASS' if condition else 'FAIL'}] {name}" + (f" :: {detail}" if detail and not condition else ""))
        if not condition:
            failures.append(name)

    print(f"Trial target: {args.base_url}")

    # 0. Optional repeatable reset.
    if not args.no_reset:
        status, body = cli.call("POST", "/api/v1/admin/reset-demo", {})
        if status == 200:
            print(f"[info] demo catalog reset -> {body.get('seed_counts')}")
        elif status == 403:
            print("[info] demo reset disabled on server; assuming a freshly seeded catalog")
        else:
            print(f"[warn] reset returned HTTP {status}: {body}")

    # 1. Health + v1.
    status, health = cli.call("GET", "/api/v1/health")
    print_json("GET /api/v1/health", health)
    expect("health 200", status == 200, f"status={status}")
    expect("health catalog_version=1", health.get("catalog_version") == 1, str(health.get("catalog_version")))

    status, v1 = cli.call("GET", f"/api/v1/supply-list?biz_date={BIZ_DATE}")
    expect("v1 supply list 200", status == 200)
    mbal_v1 = next(m for m in v1["metrics"] if m["code"] == "M-BAL")
    print_json("v1 M-BAL formula", mbal_v1["formula"])
    expect(
        "v1 M-BAL exact coefficients",
        {t["field_code"]: t["coefficient"] for t in mbal_v1["formula"]["terms"]}
        == {"F01": "1", "F03": "1", "F05": "1", "F10": "-1"},
    )
    expect(
        "v1 M-BAL earliest instant (biz 2026-12-03 -> 2026-12-04 03:20Z)",
        mbal_v1["formula"]["earliest_start_instant_utc"] == "2026-12-04T03:20:00Z",
        mbal_v1["formula"].get("earliest_start_instant_utc"),
    )

    # 2. Preview timing-blocked batch.
    status, prev = cli.call("POST", "/api/v1/switch-previews", {"field_ids": TIMING_BAD, "biz_date": BIZ_DATE})
    print_json("PREVIEW {F01,F03} (expect blocked M-PEAK late)", prev)
    expect("preview 200", status == 200)
    expect("preview effective=false", prev.get("effective") is False)
    blocked = {b["code"]: b for b in prev.get("blocked_metrics", [])}
    expect("preview blocks exactly M-PEAK", set(blocked) == {"M-PEAK"}, str(set(blocked)))
    expect("M-PEAK reason deadline_exceeded", blocked["M-PEAK"]["blocked_reason"] == "deadline_exceeded")
    expect("M-PEAK earliest 02:20 > cutoff 02:00", blocked["M-PEAK"]["earliest_start_utc"] == "02:20:00")

    # 3. Real submit of the blocked batch -> 409, state unchanged.
    status, rejected = cli.call("POST", "/api/v1/switch-requests", {"field_ids": TIMING_BAD, "note": "trial blocked"})
    print_json("SUBMIT {F01,F03} (expect HTTP 409)", rejected)
    expect("blocked submit HTTP 409", status == 409, f"status={status}")
    expect("blocked submit applied=false", rejected.get("applied") is False)
    status, health2 = cli.call("GET", "/api/v1/health")
    expect("version still 1 after rejection", health2.get("catalog_version") == 1, str(health2.get("catalog_version")))

    # 4. Apply the good batch.
    status, applied = cli.call(
        "POST", "/api/v1/switch-requests",
        {"field_ids": GOOD_BATCH, "note": "trial: stop late redundant totals"},
    )
    print_json("SUBMIT good batch (expect HTTP 201 v2)", {
        "applied": applied.get("applied"),
        "request_id": applied.get("request_id"),
        "version": applied.get("version"),
        "evaluation_counts": applied.get("evaluation", {}).get("counts"),
    })
    expect("good submit HTTP 201", status == 201, f"status={status} body={applied}")
    expect("good submit applied v2", applied.get("applied") is True and applied.get("version") == 2)

    # 5. Downstream same-version query.
    status, supply = cli.call("GET", f"/api/v1/supply-list?biz_date={BIZ_DATE}")
    print_json("GET /supply-list (current v2): fields + formulas", {
        "version": supply["version"],
        "fields": [f["code"] for f in supply["fields"]],
        "metrics": [
            {
                "code": m["code"],
                "deadline_utc": m["deadline_utc"],
                "on_time": m["on_time"],
                "terms": [f'{t["field_code"]}={t["coefficient"]}' for t in m["formula"]["terms"]],
                "earliest_start_utc": m["formula"]["earliest_start_utc"],
                "earliest_start_instant_utc": m["formula"]["earliest_start_instant_utc"],
            }
            for m in supply["metrics"]
        ],
    }, max_chars=4000)
    expect("current version is 2", supply.get("version") == 2)
    expect(
        "v2 supply fields exactly F01..F06,F10",
        [f["code"] for f in supply["fields"]] == ["F01", "F02", "F03", "F04", "F05", "F06", "F10"],
    )
    expect("all v2 metrics on time", all(m["on_time"] for m in supply["metrics"]))

    # 6. Preview stopping the critical tie field after v2.
    status, prev2 = cli.call("POST", "/api/v1/switch-previews", {"field_ids": CRITICAL})
    print_json("PREVIEW {F10} on v2 (expect M-TIE/M-BAL no formula)", prev2)
    blocked2 = {b["code"]: b["blocked_reason"] for b in prev2.get("blocked_metrics", [])}
    expect(
        "post-v2 F10 stop blocks M-TIE + M-BAL (no_exact_formula)",
        blocked2 == {"M-TIE": "no_exact_formula", "M-BAL": "no_exact_formula"},
        str(blocked2),
    )

    # 7. Version history + pinned v1.
    status, versions = cli.call("GET", "/api/v1/supply-list/versions")
    print_json("GET /supply-list/versions", versions)
    expect("versions [1,2]", [v["version"] for v in versions["versions"]] == [1, 2])
    status, old = cli.call("GET", "/api/v1/supply-list/versions/1")
    expect("pinned v1 still has 12 fields", status == 200 and len(old["fields"]) == 12)

    # 8. Server-side randomized exact equality.
    status, rc = cli.call("POST", "/api/v1/verify/random-check", {"iterations": 200, "seed": 20261204})
    print_json("POST /verify/random-check (v2)", rc)
    expect("random-check all_equal", status == 200 and rc.get("all_equal") is True, str(rc.get("failures")))

    print("\n" + "=" * 72)
    if failures:
        print(f"TRIAL FAILED: {len(failures)} assertion(s): {failures}")
        return 1
    print("TRIAL OK: switch rejection, application, versioning and exact formulas all verified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
