"""Command-line entry point: adjudicate all work orders and write reports."""

from __future__ import annotations

import json

from .engine import DATA_DIR, OUT_DIR, build_report, load_manifest, sha256_hex
from .report import render_markdown


def main() -> int:
    manifest = load_manifest()

    before = {
        order["order_id"]: sha256_hex((DATA_DIR / order["raw_bytes_file"]).read_bytes())
        for order in manifest["orders"]
    }

    report = build_report(manifest)

    after = {
        order["order_id"]: order["raw_sha256_now"] for order in report["orders"]
    }
    raw_unchanged = before == after

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    json_path = OUT_DIR / "adjudication_report.json"
    md_path = OUT_DIR / "adjudication_report.md"
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    md_path.write_text(render_markdown(report), encoding="utf-8")

    print(f"wrote {json_path}")
    print(f"wrote {md_path}")
    print(f"raw byte files unchanged during adjudication: {raw_unchanged}")
    headline = report["headline"]
    print("verdicts:")
    for candidate_id, status in headline["verdicts"].items():
        print(f"  {candidate_id:16s} {status}")
    print(f"bookable candidates: {[item['candidate_id'] for item in report['bookable_candidates']]}")
    print(f"half-char alerts: {len(report['half_char_alerts'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
