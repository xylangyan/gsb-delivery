"""Run a small end-to-end self-check of the Cangpan contract.

Usage: ``python -m cangpan``
"""

from __future__ import annotations

from . import CangpanSystem, read


def _self_check() -> int:
    doc = {"a.b": 5, "a": {"b": 3}}
    assert read(doc, "a.b") == 3
    assert read(doc, ["a.b"]) == 5

    system = CangpanSystem(
        tables={
            "source": {"list": [{"id": "A", "name": "仓物"}]},
            "target": {"page": {"items": {}}},
        }
    )
    system.adopt_object("A", "source", ["list", 0], name="仓物")
    system.publish_reference("page-one", "A", reference_id="REF-1")
    system.move(
        "A",
        "source",
        "target",
        "BATCH-SELF",
        source_path=["list", 0],
        target_path=["page", "items", "A"],
    )
    system.register_object("B", name="仓物", table="source", path=["list", 0])
    assert system.read(["list", 0], table="source")["id"] == "B"
    assert system.resolve_reference("REF-1").object.object_id == "A"
    report = system.create_report("self check", queries=[("source", ["list", 0])])
    reopened = system.reopen_report(report.report_id)
    assert reopened.read("source", ["list", 0])["id"] == "B"
    print("cangpan self-check OK")
    print(system.summary())
    return 0


if __name__ == "__main__":
    raise SystemExit(_self_check())
