"""Tests for the generalized QName namespace repair solver.

These tests guard the task's central requirement: the solver must work for
varying card counts, arbitrary per-card prefix approval tables and arbitrary
CC shells — not just the two narrated examples.  Randomized instances are
checked against an independent brute-force oracle.
"""

from __future__ import annotations

import itertools
import json
import random
import subprocess
import sys
from pathlib import Path

import pytest

from qnamerepair import xmlsource as xs
from qnamerepair.cli import main as cli_main
from qnamerepair.engine import run_job_file
from qnamerepair.model import (
    ArtifactSpec,
    DeclAuthority,
    DocumentSpec,
    Job,
    OrderSpec,
    SlotSpec,
)
from qnamerepair.planner import plan_order

REPO_ROOT = Path(__file__).resolve().parents[2]
TASK_DIR = REPO_ROOT / "gsb62521"
JOBS_DIR = TASK_DIR / "jobs"
PYTHON = sys.executable


def _receipts(tmp_path: Path) -> dict[str, dict]:
    receipts: dict[str, dict] = {}
    for job_file in sorted(JOBS_DIR.glob("*.json")):
        for receipt in run_job_file(job_file, tmp_path / "out"):
            receipts[receipt["order_id"]] = receipt
    return receipts


def test_canonical_orders_meet_exact_expectations(tmp_path: Path) -> None:
    receipts = _receipts(tmp_path)
    expected = {
        "book1_publish": ("published", 3),
        "book1_locked_jia": ("unpublishable", None),
        "book2_cc_full": ("published", 4),
        "book2_card_only": ("unpublishable", None),
        "book3_order_q": ("published", 6),
        "book3_order_s": ("published", 7),
        "book3_extra_no_prefix": ("partial", 6),
    }
    assert set(receipts) == set(expected)
    for order_id, (status, changes) in expected.items():
        receipt = receipts[order_id]
        assert receipt["status"] == status, order_id
        assert receipt["complete"] is (status == "published")
        if changes is not None:
            assert receipt["change_count"] == changes, order_id

    q = receipts["book3_order_q"]
    signature = "|".join(q["search"]["winning_signature"])
    assert all(token in signature for token in ("A=q", "B=r", "C=q", "D=r"))
    s = receipts["book3_order_s"]
    signature_s = "|".join(s["search"]["winning_signature"])
    assert all(token in signature_s for token in ("A=p", "B=p", "C=s", "D=r"))

    locked = receipts["book1_locked_jia"]
    assert any(
        row["target_id"] == "yi" and row["actual_expanded"] == "{urn:part}Oak"
        for row in locked["distortions"]
    )
    assert all(ref["ok"] for ref in locked["reference_ports"])

    card_only = receipts["book2_card_only"]
    assert {
        (row["target_id"], row["document"]) for row in card_only["distortions"]
    } == {("yi", "volume"), ("yi", "cc")}

    partial = receipts["book3_extra_no_prefix"]
    assert {card["card"] for card in partial["unresolved_cards"]} == {"E"}


def test_canonical_outputs_have_correct_expansions_and_shared_bytes(
    tmp_path: Path,
) -> None:
    receipts = _receipts(tmp_path)
    out_root = tmp_path / "out"

    def text(order_id: str, key: str) -> str:
        receipt = receipts[order_id]
        return (out_root / order_id / receipt["outputs"][key]).read_text(
            encoding="utf-8"
        )

    b1 = text("book1_publish", "doc:volume")
    rows = xs.resolve_document_slots(
        b1,
        "volume",
        [
            {
                "id": "jia",
                "locator": "root/v:codes",
                "index": 0,
                "expected_uri": "urn:part",
                "local": "Oak",
            },
            {
                "id": "yi",
                "locator": "root/v:codes",
                "index": 1,
                "expected_uri": None,
                "local": "Oak",
            },
        ],
        [],
    )[0]
    assert rows[0].ok and rows[0].lexical == "p:Oak"
    assert rows[1].ok and rows[1].uri is None

    b2_vol = text("book2_cc_full", "doc:volume")
    b2_cc = text("book2_cc_full", "doc:cc")
    for doc_id, xml, locator in [
        ("volume", b2_vol, "cardbook/e:card/e:v"),
        ("cc", b2_cc, "ccshell/e:card/e:v"),
    ]:
        resolutions, labels = xs.resolve_document_slots(
            xml,
            doc_id,
            [
                {
                    "id": "jia",
                    "locator": locator,
                    "index": 0,
                    "expected_uri": "urn:part",
                    "local": "Oak",
                },
                {
                    "id": "yi",
                    "locator": locator,
                    "index": 1,
                    "expected_uri": None,
                    "local": "Oak",
                },
            ],
            [
                {
                    "id": "check",
                    "locator": locator.rsplit("/", 1)[0] + "/check",
                    "expected_uri": "urn:part",
                    "local": "check",
                    "text": "Oak",
                }
            ],
        )
        assert all(row.ok for row in resolutions)
        assert labels[0]["ok"] and labels[0]["text_matches"]

    card_vol, _, _ = xs.extract_fragment(b2_vol, "cardbook/e:card")
    card_cc, _, _ = xs.extract_fragment(b2_cc, "ccshell/e:card")
    assert card_vol == card_cc == text("book2_cc_full", "artifact:card")

    for order_id, shell_doc, shell_locator, expected_prefix in [
        ("book3_order_q", "doc:cc_q", "shell/card[@id='C']/code", "q"),
        ("book3_order_s", "doc:cc_s", "shell/card[@id='C']/code", "s"),
    ]:
        volume = text(order_id, "doc:volume")
        shell = text(order_id, shell_doc)
        c_volume, _, _ = xs.extract_fragment(volume, "book/card[@id='C']")
        c_shell, _, _ = xs.extract_fragment(shell, "shell/card[@id='C']")
        assert c_volume == c_shell == text(order_id, "artifact:C")
        resolved = xs.resolve_document_slots(
            shell,
            "shell",
            [
                {
                    "id": "C",
                    "locator": shell_locator,
                    "index": 0,
                    "expected_uri": "urn:part",
                    "local": "Oak",
                }
            ],
            [],
        )[0][0]
        assert resolved.ok and resolved.lexical == f"{expected_prefix}:Oak"


def test_cli_run_dir_returns_zero_when_expectations_met(tmp_path: Path) -> None:
    exit_code = cli_main(["run-dir", str(JOBS_DIR), "--out", str(tmp_path / "cli-out")])
    assert exit_code == 0


def test_run_all_driver_passes_its_acceptance_matrix() -> None:
    result = subprocess.run(
        [PYTHON, str(TASK_DIR / "run_all.py")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-4000:]
    summary = json.loads(
        (TASK_DIR / "out" / "verification_summary.json").read_text(encoding="utf-8")
    )
    assert summary["failed"] == 0 and summary["total"] >= 65


# ---------------------------------------------------------------------------
# Generalized prefix-table family with an independent brute-force oracle
# ---------------------------------------------------------------------------

PREFIX_POOL = ["p", "q", "r", "s", "t", "u"]
NAMESPACES = ["urn:part", "urn:other", "urn:deck", "urn:sheet"]


def _card_fragment(card_id: str) -> str:
    return (
        f'<card id="{card_id}">\n'
        f"    <code>Oak</code>\n"
        f"    <remark>remark-{card_id}</remark>\n"
        f"  </card>"
    )


def _build_random_prefix_job(tmp_path: Path, rng: random.Random) -> tuple[Job, dict]:
    card_count = rng.randint(1, 8)
    card_ids = [chr(ord("A") + index) for index in range(card_count)]
    pool_size = rng.randint(2, min(6, card_count + 2))
    pool = PREFIX_POOL[:pool_size]
    approval: dict[str, list[str]] = {}
    for card_id in card_ids:
        size = rng.randint(1, min(3, len(pool)))
        approval[card_id] = rng.sample(pool, size)

    shared_card = rng.choice(card_ids) if rng.random() < 0.7 else None
    documents = [
        DocumentSpec(
            id="volume",
            file="volume.xml",
            role="volume",
            output_name="volume.fixed.xml",
            embeds={},
        )
    ]
    artifacts: list[ArtifactSpec] = []
    cards: list[dict] = []

    volume_cards = "\n".join(f"  {_card_fragment(card_id)}" for card_id in card_ids)
    volume_text = f'<book xmlns="urn:deck">\n{volume_cards}\n</book>\n'
    (tmp_path / "volume.xml").write_text(volume_text, encoding="utf-8")

    shell_specs: list[dict] = []
    if shared_card is not None:
        shell_count = rng.randint(1, 2)
        artifact_id = f"artifact-{shared_card}"
        artifacts.append(
            ArtifactSpec(
                id=artifact_id,
                origin="volume",
                locator=f"book/card[@id='{shared_card}']",
                output_name=f"{artifact_id}.xml",
            )
        )
        documents[0].embeds[artifact_id] = f"book/card[@id='{shared_card}']"
        for shell_index in range(shell_count):
            shell_id = f"shell{shell_index}"
            bindings = {prefix: rng.choice(NAMESPACES) for prefix in pool}
            default_ns = rng.choice(["urn:other", "urn:deck", ""])
            decls = "".join(
                f' xmlns:{prefix}="{uri}"' for prefix, uri in bindings.items()
            )
            default_attr = f' xmlns="{default_ns}"' if default_ns else ' xmlns=""'
            shell_text = (
                f"<shell{shell_index}{default_attr}{decls}>\n"
                f"  {_card_fragment(shared_card)}\n"
                f"</shell{shell_index}>\n"
            )
            shell_file = f"{shell_id}.xml"
            (tmp_path / shell_file).write_text(shell_text, encoding="utf-8")
            documents.append(
                DocumentSpec(
                    id=shell_id,
                    file=shell_file,
                    role="shell",
                    output_name=f"{shell_id}.fixed.xml",
                    embeds={
                        artifact_id: f"shell{shell_index}/card[@id='{shared_card}']"
                    },
                )
            )
            shell_specs.append(
                {
                    "id": shell_id,
                    "bindings": bindings,
                    "default": default_ns,
                    "locator": f"shell{shell_index}/card[@id='{shared_card}']",
                }
            )

    for card_id in card_ids:
        card = {
            "id": card_id,
            "locator": f"book/card[@id='{card_id}']",
            "code_locator": "code",
            "approved": approval[card_id],
            "expected_uri": "urn:part",
            "local": "Oak",
        }
        if card_id == shared_card:
            card["artifact"] = f"artifact-{card_id}"
        cards.append(card)

    order = OrderSpec(
        id="random-order",
        kind="prefix_table",
        cards=cards,
        root_site={"document": "volume", "locator": "book", "uri": "urn:part"},
    )
    job = Job(
        job_id="random",
        title="random",
        base_dir=tmp_path,
        documents=documents,
        artifacts=artifacts,
        slots=[],
        labels=[],
        orders=[order],
    )
    meta = {
        "card_ids": card_ids,
        "approval": approval,
        "shared_card": shared_card,
        "shells": shell_specs,
    }
    return job, meta


def _oracle_minimum(job: Job, meta: dict) -> int | None:
    """Independent exhaustive optimum over prefix assignments."""
    card_ids = meta["card_ids"]
    domains = [meta["approval"][card_id] for card_id in card_ids]
    best: int | None = None
    for assignment in itertools.product(*domains):
        chosen = dict(zip(card_ids, assignment, strict=True))
        distinct = set(assignment)
        cost = len(assignment) + len(distinct)
        root_decls = "".join(
            f' xmlns:{prefix}="urn:part"' for prefix in sorted(distinct)
        )
        volume = (
            '<book xmlns="urn:deck"'
            + root_decls
            + ">\n"
            + "\n".join(
                f'  <card id="{card_id}">\n    <code>{chosen[card_id]}:Oak</code>\n'
                f"    <remark>remark-{card_id}</remark>\n  </card>"
                for card_id in card_ids
            )
            + "\n</book>\n"
        )
        targets = [
            {
                "id": card_id,
                "locator": f"book/card[@id='{card_id}']/code",
                "index": 0,
                "expected_uri": "urn:part",
                "local": "Oak",
            }
            for card_id in card_ids
        ]
        volume_rows = xs.resolve_document_slots(volume, "volume", targets, [])[0]
        if not all(row.ok for row in volume_rows):
            continue
        shared = meta["shared_card"]
        if shared is not None:
            prefix = chosen[shared]
            for shell in meta["shells"]:
                root_tag = shell["id"]
                shell_text = (
                    f'<{root_tag} xmlns="{shell["default"]}"'
                    + "".join(f' xmlns:{p}="{u}"' for p, u in shell["bindings"].items())
                    + ">\n"
                    + f'  <card id="{shared}">\n    <code>{prefix}:Oak</code>\n'
                    f"    <remark>remark-{shared}</remark>\n  </card>\n</{root_tag}>\n"
                )
                shell_target = [
                    {
                        "id": shared,
                        "locator": f"{shell['locator']}/code",
                        "index": 0,
                        "expected_uri": "urn:part",
                        "local": "Oak",
                    }
                ]
                shell_rows = xs.resolve_document_slots(
                    shell_text, shell["id"], shell_target, []
                )[0]
                if not shell_rows[0].ok:
                    break
            else:
                if best is None or cost < best:
                    best = cost
        elif best is None or cost < best:
            best = cost
    return best


@pytest.mark.parametrize("seed", list(range(40)))
def test_random_prefix_instances_match_brute_force_oracle(
    tmp_path: Path, seed: int
) -> None:
    rng = random.Random(1000 + seed)
    job, meta = _build_random_prefix_job(tmp_path, rng)
    outcome = plan_order(job, job.orders[0])
    oracle = _oracle_minimum(job, meta)

    if oracle is not None:
        assert outcome.status == "published", outcome.diagnosis
        assert outcome.optimal_cost == oracle, (
            seed,
            outcome.optimal_cost,
            oracle,
            meta,
        )
        assert outcome.materialized is not None
        assert outcome.materialized.change_count == oracle
        for doc_id, rows in outcome.evaluation.resolutions.items():
            assert all(row.ok for row in rows), (
                seed,
                doc_id,
                [r.as_dict() for r in rows],
            )
    else:
        assert outcome.status in ("partial", "unpublishable")
        assert outcome.unresolved_cards or outcome.diagnosis.get("unresolved_cards")


def test_two_shells_force_common_prefix_or_partial(tmp_path: Path) -> None:
    job, _ = _build_random_prefix_job(tmp_path, random.Random(7))
    # Force a deterministic two-shell instance around card C.
    (tmp_path / "volume.xml").write_text(
        '<book xmlns="urn:deck">\n'
        '  <card id="A">\n    <code>Oak</code>\n    <remark>r</remark>\n  </card>\n'
        '  <card id="C">\n    <code>Oak</code>\n    <remark>r</remark>\n  </card>\n'
        "</book>\n",
        encoding="utf-8",
    )
    (tmp_path / "shell_q.xml").write_text(
        '<shell xmlns="urn:other" xmlns:q="urn:part" xmlns:s="urn:other">\n'
        '  <card id="C">\n    <code>Oak</code>\n    <remark>r</remark>\n  </card>\n'
        "</shell>\n",
        encoding="utf-8",
    )
    (tmp_path / "shell_s.xml").write_text(
        '<shell xmlns="urn:other" xmlns:q="urn:other" xmlns:s="urn:part">\n'
        '  <card id="C">\n    <code>Oak</code>\n    <remark>r</remark>\n  </card>\n'
        "</shell>\n",
        encoding="utf-8",
    )
    job.documents = [
        DocumentSpec(
            id="volume",
            file="volume.xml",
            role="volume",
            output_name="volume.fixed.xml",
            embeds={"CARD_C": "book/card[@id='C']"},
        ),
        DocumentSpec(
            id="shell_q",
            file="shell_q.xml",
            role="shell",
            embeds={"CARD_C": "shell/card[@id='C']"},
        ),
        DocumentSpec(
            id="shell_s",
            file="shell_s.xml",
            role="shell",
            embeds={"CARD_C": "shell/card[@id='C']"},
        ),
    ]
    job.artifacts = [
        ArtifactSpec(id="CARD_C", origin="volume", locator="book/card[@id='C']")
    ]
    job.orders[0].cards = [
        {
            "id": "A",
            "locator": "book/card[@id='A']",
            "code_locator": "code",
            "approved": ["p", "q"],
            "expected_uri": "urn:part",
            "local": "Oak",
        },
        {
            "id": "C",
            "locator": "book/card[@id='C']",
            "code_locator": "code",
            "approved": ["q", "s"],
            "artifact": "CARD_C",
            "expected_uri": "urn:part",
            "local": "Oak",
        },
    ]
    outcome = plan_order(job, job.orders[0])
    assert outcome.status == "partial"
    assert {card["card"] for card in outcome.unresolved_cards} == {"C"}


# ---------------------------------------------------------------------------
# Generic shared-QName planner beyond the narrative examples
# ---------------------------------------------------------------------------


def test_generic_three_token_code_item_minimum_plan(tmp_path: Path) -> None:
    (tmp_path / "doc.xml").write_text(
        '<doc xmlns="urn:root">\n  <item>Oak Oak Oak</item>\n</doc>\n', encoding="utf-8"
    )
    job = Job(
        job_id="generic",
        title="generic",
        base_dir=tmp_path,
        documents=[
            DocumentSpec(
                id="doc",
                file="doc.xml",
                role="volume",
                output_name="doc.fixed.xml",
                embeds={"item": "doc/item"},
            )
        ],
        artifacts=[
            ArtifactSpec(
                id="item", origin="doc", locator="doc/item", output_name="item.xml"
            )
        ],
        slots=[
            SlotSpec(
                id="t0",
                artifact="item",
                locator=".",
                index=0,
                expected_uri="urn:part",
                mutable=True,
                rewrite_prefixes=["a"],
            ),
            SlotSpec(
                id="t1",
                artifact="item",
                locator=".",
                index=1,
                expected_uri=None,
                mutable=False,
            ),
            SlotSpec(
                id="t2",
                artifact="item",
                locator=".",
                index=2,
                expected_uri="urn:other",
                mutable=True,
                rewrite_prefixes=["b"],
            ),
        ],
        labels=[],
        orders=[
            OrderSpec(
                id="generic-order",
                kind="shared_qname",
                mutable_slots=["t0", "t2"],
                declarations=[
                    DeclAuthority(
                        artifact="item",
                        locator=".",
                        default_allowed=True,
                        default_values=["", "urn:part", "urn:other"],
                    ),
                    DeclAuthority(
                        artifact="item", locator=".", prefixes_allowed=["a", "b"]
                    ),
                ],
            )
        ],
    )
    outcome = plan_order(job, job.orders[0])
    assert outcome.status == "published"
    assert outcome.optimal_cost == 5
    final = outcome.materialized.doc_final["doc"]
    assert (
        '<item xmlns="" xmlns:a="urn:part" xmlns:b="urn:other">a:Oak Oak b:Oak</item>'
        in final
    )
    rows = outcome.evaluation.resolutions["doc"]
    assert [(row.target_id, row.uri, row.ok) for row in rows] == [
        ("t0", "urn:part", True),
        ("t1", None, True),
        ("t2", "urn:other", True),
    ]


def test_generic_locked_conflict_is_unpublishable_with_diagnosis(
    tmp_path: Path,
) -> None:
    (tmp_path / "doc.xml").write_text(
        '<doc xmlns="urn:root"><item>Oak Oak</item></doc>\n', encoding="utf-8"
    )
    job = Job(
        job_id="conflict",
        title="conflict",
        base_dir=tmp_path,
        documents=[
            DocumentSpec(
                id="doc", file="doc.xml", role="volume", embeds={"item": "doc/item"}
            )
        ],
        artifacts=[ArtifactSpec(id="item", origin="doc", locator="doc/item")],
        slots=[
            SlotSpec(
                id="a",
                artifact="item",
                locator=".",
                index=0,
                expected_uri="urn:part",
                mutable=False,
            ),
            SlotSpec(
                id="b",
                artifact="item",
                locator=".",
                index=1,
                expected_uri=None,
                mutable=False,
            ),
        ],
        labels=[],
        orders=[
            OrderSpec(
                id="conflict-order",
                kind="shared_qname",
                mutable_slots=[],
                declarations=[
                    DeclAuthority(
                        artifact="item",
                        locator=".",
                        default_allowed=True,
                        default_values=["", "urn:part"],
                    )
                ],
            )
        ],
    )
    outcome = plan_order(job, job.orders[0])
    assert outcome.status == "unpublishable"
    assert outcome.diagnosis["structural_conflicts"]
    assert outcome.evaluation.distortion_rows()


def test_source_scanner_locators_and_token_spans() -> None:
    text = (
        '<root xmlns="urn:p" xmlns:v="urn:d"><v:codes id="x">Oak  Oak</v:codes></root>'
    )
    node = xs.find_node(text, "root/v:codes[@id='x']")
    assert node.tag.local == "codes"
    assert node.tag.attr("id").value == "x"
    fragment, _, _ = xs.extract_fragment(text, "root/v:codes")
    assert fragment.startswith("<v:codes") and fragment.endswith("</v:codes>")
    tokens = xs.token_spans(node.text_ranges[0], text)
    assert [token[2] for token in tokens] == ["Oak", "Oak"]
    edit = xs.replace_token_edit(text, "root/v:codes", 1, "q:Oak", "unit")
    patched = xs.apply_edits(text, [edit])
    assert (
        patched
        == '<root xmlns="urn:p" xmlns:v="urn:d"><v:codes id="x">Oak  q:Oak</v:codes></root>'
    )
