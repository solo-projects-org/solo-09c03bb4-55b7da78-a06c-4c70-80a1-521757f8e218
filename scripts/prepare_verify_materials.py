#!/usr/bin/env python3
"""Prepare / retry persisted recompute materials for historical verify calls.

Thin wrapper around ``python -m app.materials`` so operators can run the
"复算资料备齐" step outside the API (also useful inside the Compose volume):

    python3 scripts/prepare_verify_materials.py                 # all versions
    python3 scripts/prepare_verify_materials.py --version 1    # one version
    python3 scripts/prepare_verify_materials.py \
        --version 1 --metric-code M-BAL                         # one metric

Environment:
    ENERGY_DB=/data/energy.db   # same SQLite volume the API uses

Exit code 0 = all requested materials written; 1 = partial/write error;
2 = bad request (unknown version/metric).
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.materials import cli_main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(cli_main())
