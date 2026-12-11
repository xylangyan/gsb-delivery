#!/usr/bin/env python3
"""Generate and solve a NON-canonical generalized instance.

This proves the solver is not hard-wired to the four narrated cards:
six cards F..K with different approval tables and TWO fixed CC shells that
both embed card H byte-identically.  The script writes the input archive,
runs the planner/engine and rechecks every expansion with lxml.

Expected optimum (independently derived): H is forced to ``q`` because only
``q`` is bound to urn:part in both shells; F shares ``q``; G and I share
``r``; J and K share ``u``.  That is 6 token rewrites + 3 root declarations
(``q``, ``r``, ``u``) = 9 change locations.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from lxml import etree

WORKSPACE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKSPACE))

from qnamerepair import xmlsource as xs  # noqa: E402
from qnamerepair.engine import run_order  # noqa: E402
from qnamerepair.model import (  # noqa: E402
    ArtifactSpec,
    DocumentSpec,
    Job,
    OrderSpec,
)

DEMO_DIR = Path(__file__).resolve().parent / "examples" / "generated"
INPUT_DIR = DEMO_DIR / "input"
OUT_DIR = DEMO_DIR / "out"

APPROVAL = {
    "F": ["p", "q"],
    "G": ["p", "r"],
    "H": ["q", "s"],
    "I": ["r", "t"],
    "J": ["s", "u"],
    "K": ["t", "u"],
}
CARDS = list(APPROVAL)
SHARED = "H"


def card_fragment(card_id: str) -> str:
    return (
        f'<card id="{card_id}">\n'
        f"    <code>Oak</code>\n"
        f"    <remark>demo remark {card_id}</remark>\n"
        f"  </card>"
    )


def write_inputs() -> None:
    INPUT_DIR.mkdir(parents=True, exist_ok=True)
    volume_cards = "\n".join(f"  {card_fragment(card_id)}" for card_id in CARDS)
    (INPUT_DIR / "volume.xml").write_text(
        f'<book xmlns="urn:deck" xmlns:k="urn:keep">\n{volume_cards}\n'
        '  <k:issued>locked published field</k:issued>\n</book>\n',
        encoding="utf-8",
    )
    shell_one = (
        '<cc1 xmlns="urn:other" xmlns:q="urn:part" xmlns:s="urn:other" '
        'xmlns:p="urn:other" xmlns:r="urn:other" xmlns:t="urn:other" xmlns:u="urn:other">\n'
        f"  {card_fragment(SHARED)}\n</cc1>\n"
    )
    shell_two = (
        '<cc2 xmlns="urn:deck" xmlns:q="urn:part" xmlns:s="urn:deck" '
        'xmlns:p="urn:deck" xmlns:r="urn:deck" xmlns:t="urn:deck" xmlns:u="urn:deck">\n'
        f"  {card_fragment(SHARED)}\n</cc2>\n"
    )
    (INPUT_DIR / "cc1.xml").write_text(shell_one, encoding="utf-8")
    (INPUT_DIR / "cc2.xml").write_text(shell_two, encoding="utf-8")


def build_job() -> Job:
    documents = [
        DocumentSpec(
            id="volume",
            file="volume.xml",
            role="volume",
            output_name="volume.fixed.xml",
            embeds={f"CARD_{SHARED}": f"book/card[@id='{SHARED}']"},
        ),
        DocumentSpec(
            id="cc1",
            file="cc1.xml",
            role="shell",
            output_name="cc1.fixed.xml",
            embeds={f"CARD_{SHARED}": f"cc1/card[@id='{SHARED}']"},
        ),
        DocumentSpec(
            id="cc2",
            file="cc2.xml",
            role="shell",
            output_name="cc2.fixed.xml",
            embeds={f"CARD_{SHARED}": f"cc2/card[@id='{SHARED}']"},
        ),
    ]
    artifacts = [
        ArtifactSpec(
            id=f"CARD_{SHARED}",
            origin="volume",
            locator=f"book/card[@id='{SHARED}']",
            output_name=f"card_{SHARED}.shared.xml",
        )
    ]
    cards = []
    for card_id in CARDS:
        card = {
            "id": card_id,
            "locator": f"book/card[@id='{card_id}']",
            "code_locator": "code",
            "approved": APPROVAL[card_id],
            "expected_uri": "urn:part",
            "local": "Oak",
        }
        if card_id == SHARED:
            card["artifact"] = f"CARD_{SHARED}"
        cards.append(card)
    order = OrderSpec(
        id="demo-six-cards-two-shells",
        title="泛化演示：6 张卡 + 两张抄送外壳",
        kind="prefix_table",
        cards=cards,
        root_site={"document": "volume", "locator": "book", "uri": "urn:part"},
        expected_status="published",
        expected_changes=9,
    )
    return Job(
        job_id="generic-demo-six-cards",
        title="Generalized prefix-table + multi-shell demo",
        base_dir=INPUT_DIR,
        documents=documents,
        artifacts=artifacts,
        slots=[],
        labels=[],
        orders=[order],
    )


def main() -> int:
    write_inputs()
    job = build_job()
    receipt = run_order(job, order_id=job.orders[0].id, out_root=OUT_DIR)

    order_dir = OUT_DIR / job.orders[0].id
    volume_text = (order_dir / "volume.fixed.xml").read_text(encoding="utf-8")
    cc1_text = (order_dir / "cc1.fixed.xml").read_text(encoding="utf-8")
    cc2_text = (order_dir / "cc2.fixed.xml").read_text(encoding="utf-8")
    shared_text = (order_dir / f"card_{SHARED}.shared.xml").read_text(encoding="utf-8")

    targets = [
        {
            "id": card_id,
            "locator": f"book/card[@id='{card_id}']/code",
            "index": 0,
            "expected_uri": "urn:part",
            "local": "Oak",
        }
        for card_id in CARDS
    ]
    volume_rows = xs.resolve_document_slots(volume_text, "volume", targets, [])[0]
    assert all(row.ok for row in volume_rows), [row.as_dict() for row in volume_rows]
    for doc_id, text, root in [
        ("cc1", cc1_text, f"cc1/card[@id='{SHARED}']/code"),
        ("cc2", cc2_text, f"cc2/card[@id='{SHARED}']/code"),
    ]:
        rows = xs.resolve_document_slots(
            text,
            doc_id,
            [{"id": SHARED, "locator": root, "index": 0, "expected_uri": "urn:part", "local": "Oak"}],
            [],
        )[0]
        assert rows[0].ok and rows[0].lexical == "q:Oak", rows[0].as_dict()

    h_volume, _, _ = xs.extract_fragment(volume_text, f"book/card[@id='{SHARED}']")
    h_cc1, _, _ = xs.extract_fragment(cc1_text, f"cc1/card[@id='{SHARED}']")
    h_cc2, _, _ = xs.extract_fragment(cc2_text, f"cc2/card[@id='{SHARED}']")
    assert h_volume == h_cc1 == h_cc2 == shared_text

    root_nsmap = dict(etree.fromstring(volume_text.encode("utf-8")).nsmap)
    assert root_nsmap.get(None) == "urn:deck"
    assert {p: root_nsmap.get(p) for p in ("q", "r", "u")} == {
        "q": "urn:part",
        "r": "urn:part",
        "u": "urn:part",
    }
    assert receipt["status"] == "published"
    assert receipt["change_count"] == 9, receipt["change_count"]
    signature = "|".join(receipt["search"]["winning_signature"])
    expected_signature = "F=q|G=r|H=q|I=r|J=u|K=u"
    assert signature == expected_signature, signature

    summary = {
        "instance": "6 cards F-K, approval tables varied, 2 CC shells sharing H",
        "status": receipt["status"],
        "change_count": receipt["change_count"],
        "winning_signature": receipt["search"]["winning_signature"],
        "all_volume_expansions": {row.target_id: f"{{{row.uri}}}{row.local}" for row in volume_rows},
        "shared_card_byte_identical_across_three_outputs": True,
        "receipt": str(order_dir / "receipt.json"),
        "report": str(order_dir / "report.md"),
    }
    (DEMO_DIR / "demo_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
