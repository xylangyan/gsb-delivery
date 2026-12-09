#!/usr/bin/env python3
"""Independent re-check entry point for the GSB1109-PERSONAL-62386 delivery.

Reopens ``delivery/`` artifacts through the pyformlang label-issuance
package and replays every credential, three-way label and difference-word
check.  Run with the project virtualenv::

    .venv/bin/python delivery/verify_delivery.py

or, after installing pyformlang, ``python3 delivery/verify_delivery.py``.
"""

import os
import sys

DELIVERY_DIR = os.path.dirname(os.path.abspath(__file__))
WORKSPACE_DIR = os.path.dirname(DELIVERY_DIR)
if WORKSPACE_DIR not in sys.path:
    sys.path.insert(0, WORKSPACE_DIR)

from pyformlang.label_issuance.cli import verify_delivery  # noqa: E402


def main() -> int:
    report = verify_delivery(DELIVERY_DIR)
    for check in report["checks"]:
        print("[%s] %s" % ("PASS" if check["ok"] else "FAIL", check["id"]))
    print("Verification OK: %s" % report["ok"])
    print("Report: %s" % os.path.join(DELIVERY_DIR,
                                       "verification_report.json"))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
