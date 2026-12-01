"""Local acceptance run for the multi-branch archive ingest.

No running Zotero instance is needed: the script writes the three intake
batches of the two-branch story into a temporary directory as JSON documents,
loads them with load_archive(), and prints the two downstream views.

Run it with:  python example/local_archive_ingest.py
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from pyzotero import ItemRef, load_archive

BRANCHES = ["甲", "乙"]


def document(*batches: dict) -> dict:
    return {
        "format": "pyzotero-archive",
        "version": 1,
        "branches": BRANCHES,
        "batches": list(batches),
    }


# First intake: r1 names 乙/K in full; r2 only names the bare key K (pending).
first_batch = {
    "received": 1,
    "records": [
        {
            "key": "r1",
            "branch": "乙",
            "voucher": "v1",
            "source": "乙/book1",
            "items": [
                {"key": "book1", "branch": "乙", "data": {"title": "First book"}},
                {"key": "K", "branch": "乙", "data": {"title": "B K"}},
            ],
            "relations": [{"predicate": "dc:replaces", "target": "乙/K"}],
        },
        {
            "key": "r2",
            "branch": "乙",
            "voucher": "v2",
            "source": "乙/book2",
            "items": [
                {"key": "book2", "branch": "乙", "data": {"title": "Second book"}},
            ],
            "relations": [{"predicate": "dc:relation", "target": "K"}],
        },
    ],
}

# Second intake: 甲 registers its own K; voucher v3 corrects r2 onto 甲/K.
second_batch = {
    "received": 2,
    "records": [
        {
            "key": "r3",
            "branch": "甲",
            "voucher": "v3",
            "items": [{"key": "K", "branch": "甲", "data": {"title": "A K"}}],
            "corrects": [
                {
                    "record": "r2",
                    "predicate": "dc:relation",
                    "was": "K",
                    "target": "甲/K",
                    "voucher": "v3",
                }
            ],
        }
    ],
}

# Third intake: 乙 cancels its K.
third_batch = {
    "received": 3,
    "records": [{"key": "r4", "branch": "乙", "withdrawals": ["乙/K"]}],
}


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        for name, batches in (
            ("01-first.json", (first_batch,)),
            ("02-second.json", (second_batch,)),
            ("03-third.json", (third_batch,)),
        ):
            (directory / name).write_text(
                json.dumps(document(*batches), ensure_ascii=False), encoding="utf-8"
            )
        archive = load_archive(directory)

    print("Branches:", archive.branches)
    print("\nCurrent search for key K (withdrawn item hidden):")
    for ref in archive.search("K"):
        print(" ", ref, "->", archive.item(ref).data.get("title"))

    print("\nCitations view: edges still followable to find more books")
    for edge in archive.citations():
        print(f"  {edge.source_record}: {edge.predicate} -> {edge.target}")

    print("\nProvenance view: every assertion that ever cited 乙/K")
    for edge in archive.provenance(ItemRef("乙", "K")):
        print(
            f"  record {edge.source_record}, voucher {edge.voucher}, "
            f"address was {edge.raw_target!r}"
        )

    print("\nProvenance view: every assertion that ever cited 甲/K")
    for edge in archive.provenance("甲/K"):
        print(
            f"  record {edge.source_record}, voucher {edge.voucher}, "
            f"corrected_by {edge.corrected_by}"
        )

    print("\nCorrection history (superseded versions are retained):")
    for edge in archive.history():
        print(f"  {edge.source_record}: {edge.raw_target!r} (target was unbound)")


if __name__ == "__main__":
    main()
