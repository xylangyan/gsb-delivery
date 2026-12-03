"""Acceptance tests for the GSB1109-PERSONAL-59933 spot-check assembly rules.

Every clause of the task brief is encoded here: coordinate-based scope identity
with repeated display ids, minimal marker synthesis for the two readers,
ledger provenance for markers borrowed from unselected sentences, conllu
read-back, pending records, segment cache seek queries, and the signed-prefix
handoff (replace middle -> restore, cross-target boundary contrast, freeze halt
and disk resume).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import conllu

from spotcheck import (
    HandoffHalted,
    HandoffSession,
    SelectionItem,
    SourceArchive,
    build_or_load_cache,
    build_product,
    markers_from_unselected_sentences,
    query_cached_sentence,
    verify_build,
)
from spotcheck.cli import main as cli_main
from spotcheck.scenario import run_demo


A_CANONICAL = """\
# newdoc id = D
# newpar id = p1
# sent_id = A-1
# text = A sentence 1
1\ta1\ta\tX\t_\t_\t0\troot\t_\t_
2\t。\t。\tPUNCT\t_\t_\t1\tpunct\t1:punct\t_

# sent_id = A-2
# text = A sentence 2 inherits p1
1\ta2\ta\tX\t_\t_\t0\troot\t_\t_
2\t。\t。\tPUNCT\t_\t_\t1\tpunct\t1:punct\t_

# newpar id = p2
# sent_id = A-3
# text = A sentence 3 switches to p2
1\ta3\ta\tX\t_\t_\t0\troot\t_\t_
2\t。\t。\tPUNCT\t_\t_\t1\tpunct\t1:punct\t_
"""

B_CANONICAL = """\
# newdoc id = D
# newpar id = p1
# sent_id = B-1
# text = B sentence 1, same display D/p1 but different range
1\tb1\tb\tY\t_\t_\t0\troot\t_\t_
2\t。\t。\tPUNCT\t_\t_\t1\tpunct\t1:punct\t_
"""

EXTENDED_A = """\
# newdoc id = D
# newpar id = p1
# sent_id = H-A-1
1\th1\th\tX\t_\t_\t0\troot\t_\t_

# sent_id = H-A-2
# text = approved ordinary sentence in D/p1
1\th2\th\tX\t_\t_\t0\troot\t_\t_

# newpar id = p2
# sent_id = H-A-3
1\th3\th\tX\t_\t_\t0\troot\t_\t_

# sent_id = H-A-4
# text = ordinary D/p2 continuation
1\th4\th\tX\t_\t_\t0\troot\t_\t_

# newdoc id = E
# newpar id = q1
# sent_id = H-A-5
# text = another original document of shared source A
1\th5\th\tX\t_\t_\t0\troot\t_\t_

# sent_id = H-A-6
# text = replacement sentence Y, ordinary E/q1 continuation
1\th6\th\tX\t_\t_\t0\troot\t_\t_
"""

EXTENDED_B = """\
# newdoc id = D
# newpar id = p1
# sent_id = H-B-1
1\tb1\tb\tY\t_\t_\t0\troot\t_\t_
"""


def canonical_archive() -> SourceArchive:
    return SourceArchive.from_texts({"A": A_CANONICAL, "B": B_CANONICAL})


def scope_lines(build) -> dict:
    return {
        block.position: [
            action.raw for action in block.plan.actions if action.action in ("kept", "injected")
        ]
        for block in build.blocks
    }


class TestCanonicalSmallSample:
    def test_jia_three_picks_attributed_to_their_own_ranges(self):
        archive = canonical_archive()
        jia = build_product(
            archive,
            [SelectionItem("A", 1), SelectionItem("B", 0), SelectionItem("A", 2)],
            "jia",
        )

        assert not jia.issues
        verification = verify_build(jia)
        assert verification["ok"], [c for c in verification["checks"] if not c["ok"]]

        parsed = conllu.parse(jia.text)
        assert [sentence.metadata["sent_id"] for sentence in parsed] == ["A-2", "B-1", "A-3"]

        assert scope_lines(jia) == {
            0: ["# newdoc id = D", "# newpar id = p1"],
            1: ["# newdoc id = D", "# newpar id = p1"],
            2: ["# newdoc id = D", "# newpar id = p2"],
        }

        attribution = [
            (entry.source["source"], entry.source["sentence_index"]) for entry in jia.ledger_entries
        ]
        assert attribution == [("A", 1), ("B", 0), ("A", 2)]

        doc_anchors = [entry.intended_scope["doc"]["key"] for entry in jia.ledger_entries]
        par_anchors = [entry.intended_scope["par"]["key"] for entry in jia.ledger_entries]
        assert doc_anchors == [["A", 0, 0], ["B", 0, 0], ["A", 0, 0]]
        assert par_anchors == [["A", 0, 1], ["B", 0, 1], ["A", 2, 0]]

    def test_jia_same_display_name_keeps_distinct_document_restarts(self):
        jia = build_product(
            canonical_archive(),
            [SelectionItem("A", 1), SelectionItem("B", 0), SelectionItem("A", 2)],
            "jia",
        )
        # Every Jia block opens a document boundary in the target stream: the
        # B block returns display "D" but the ledger anchor is B's own marker.
        parsed = conllu.parse(jia.text)
        assert [s.metadata.get("newdoc id") for s in parsed] == ["D", "D", "D"]
        b_entry = jia.ledger_entries[1]
        b_actions = [a for a in b_entry.actions if a.action == "kept"]
        assert {a.anchor.source for a in b_actions} == {"B"}
        assert all(a.anchor.source == "A" for a in jia.ledger_entries[0].actions if a.action == "injected")

    def test_yi_only_switches_paragraph_at_second_pick(self):
        yi = build_product(
            canonical_archive(),
            [SelectionItem("A", 1), SelectionItem("A", 2)],
            "yi",
        )
        assert verify_build(yi)["ok"]
        assert scope_lines(yi) == {
            0: ["# newdoc id = D", "# newpar id = p1"],
            1: ["# newpar id = p2"],
        }
        parsed = conllu.parse(yi.text)
        assert parsed[0].metadata.get("newdoc id") == "D"
        assert parsed[1].metadata.get("newdoc id") is None
        assert parsed[1].metadata.get("newpar id") == "p2"
        assert [(e.source["source"], e.source["sentence_index"]) for e in yi.ledger_entries] == [
            ("A", 1),
            ("A", 2),
        ]

    def test_ledger_reports_markers_borrowed_from_unselected_sentences(self):
        jia = build_product(
            canonical_archive(),
            [SelectionItem("A", 1), SelectionItem("B", 0), SelectionItem("A", 2)],
            "jia",
        )
        borrowed = markers_from_unselected_sentences(jia)
        assert [(item["output_position"], item["kind"], item["anchor"]) for item in borrowed] == [
            (0, "newdoc", {"source": "A", "sentence_index": 0, "marker_line_index": 0}),
            (0, "newpar", {"source": "A", "sentence_index": 0, "marker_line_index": 1}),
            (2, "newdoc", {"source": "A", "sentence_index": 0, "marker_line_index": 0}),
        ]

        yi = build_product(
            canonical_archive(),
            [SelectionItem("A", 1), SelectionItem("A", 2)],
            "yi",
        )
        yi_borrowed = markers_from_unselected_sentences(yi)
        assert {(item["output_position"], item["kind"]) for item in yi_borrowed} == {
            (0, "newdoc"),
            (0, "newpar"),
        }

    def test_token_and_enhanced_deps_rows_and_other_comments_unchanged(self):
        source_with_extra_comment = A_CANONICAL.replace(
            "# text = A sentence 2 inherits p1\n",
            "# text = A sentence 2 inherits p1\n# reviewer note = keep me\n# bare comment preserved\n",
        )
        archive = SourceArchive.from_texts({"A": source_with_extra_comment})
        build = build_product(archive, [SelectionItem("A", 1)], "x")
        assert verify_build(build)["ok"]
        block = build.blocks[0].text
        assert "# reviewer note = keep me" in block
        assert "# bare comment preserved" in block
        source_token_lines = archive.get("A").sentence(1).token_lines()
        emitted_token_lines = [line for line in block.split("\n") if not line.startswith("#")]
        assert emitted_token_lines == source_token_lines
        assert "1\ta2\ta\tX\t_\t_\t0\troot\t_\t_" in block
        assert "1:punct" in block


class TestMarkerMinimality:
    def test_adjacent_same_paragraph_picks_add_no_boundary(self):
        archive = canonical_archive()
        build = build_product(archive, [SelectionItem("A", 0), SelectionItem("A", 1)], "adj")
        assert scope_lines(build) == {
            0: ["# newdoc id = D", "# newpar id = p1"],
            1: [],
        }
        assert build.blocks[1].text == archive.get("A").sentence(1).block
        assert verify_build(build)["ok"]

    def test_out_of_order_marker_sentence_strips_erroneous_restart(self):
        archive = canonical_archive()
        build = build_product(archive, [SelectionItem("A", 1), SelectionItem("A", 0)], "order")
        first = build.blocks[0]
        assert [a.action for a in first.plan.actions if a.action in ("kept", "injected")] == [
            "injected",
            "injected",
        ]
        second = build.blocks[1]
        removed = [a for a in second.plan.actions if a.action == "removed"]
        assert {a.kind for a in removed} == {"newdoc", "newpar"}
        assert not any(line.startswith("# new") for line in second.text.split("\n"))
        assert "# sent_id = A-1" in second.text
        assert verify_build(build)["ok"]
        parsed = conllu.parse(build.text)
        assert [s.metadata["sent_id"] for s in parsed] == ["A-2", "A-1"]

    def test_repeated_marker_sentence_second_copy_does_not_restart(self):
        archive = canonical_archive()
        build = build_product(archive, [SelectionItem("A", 0), SelectionItem("A", 0)], "repeat")
        assert scope_lines(build)[0] == ["# newdoc id = D", "# newpar id = p1"]
        assert scope_lines(build)[1] == []
        assert len([a for a in build.blocks[1].plan.actions if a.action == "removed"]) == 2
        assert verify_build(build)["ok"]

    def test_duplicate_sent_id_preserved_and_index_resolution_works(self):
        text = A_CANONICAL.replace("# sent_id = A-3", "# sent_id = DUP")
        text = text.replace("# sent_id = A-1", "# sent_id = DUP")
        archive = SourceArchive.from_texts({"A": text})
        build = build_product(
            archive,
            [SelectionItem("A", 0), SelectionItem("A", 2)],
            "dup",
        )
        assert verify_build(build)["ok"]
        parsed = conllu.parse(build.text)
        assert [s.metadata["sent_id"] for s in parsed] == ["DUP", "DUP"]


class TestPendingRecords:
    def test_ambiguous_sent_id_is_recorded_not_guessed(self):
        text = A_CANONICAL.replace("# sent_id = A-1", "# sent_id = DUP").replace(
            "# sent_id = A-3", "# sent_id = DUP"
        )
        archive = SourceArchive.from_texts({"A": text})
        build = build_product(archive, [SelectionItem("A", sent_id="DUP")], "pend")
        codes = [issue.code for issue in build.issues]
        assert "ambiguous_source_range" in codes
        assert build.blocks == []

    def test_missing_sent_id_recorded(self):
        archive = canonical_archive()
        build = build_product(archive, [SelectionItem("A", sent_id="nope")], "pend")
        assert any(issue.code == "sentence_not_found" for issue in build.issues)

    def test_unknown_source_recorded(self):
        archive = canonical_archive()
        build = build_product(archive, [SelectionItem("Z", 0)], "pend")
        assert any(issue.code == "unknown_source" for issue in build.issues)

    def test_missing_ancestor_marker_recorded_without_borrowing(self):
        orphan = """\
# newpar id = orphan-p
# sent_id = O-1
1\to1\to\tO\t_\t_\t0\troot\t_\t_

# sent_id = O-2
1\to2\to\tO\t_\t_\t0\troot\t_\t_
"""
        archive = SourceArchive.from_texts({"O": orphan, "A": A_CANONICAL})
        build = build_product(archive, [SelectionItem("O", 1)], "orphan")
        assert any(issue.code == "missing_ancestor_marker" for issue in build.issues)
        assert "# newdoc" not in build.text
        assert verify_build(build)["ok"]


class TestSegmentCache:
    def _long_source(self, path: Path, n: int = 60) -> Path:
        blocks = []
        for index in range(n):
            comments = []
            if index == 0:
                comments = ["# newdoc id = L-D", "# newpar id = L-p1"]
            elif index == 20:
                comments = ["# newpar id = L-p2"]
            elif index == 40:
                comments = ["# newdoc id = L-E", "# newpar id = L-q1"]
            comments.append(f"# sent_id = L-{index + 1:03d}")
            blocks.append("\n".join(comments + ["1\tw\tw\tNOUN\t_\t_\t0\troot\t_\t_"]))
        path.write_text("\n\n".join(blocks) + "\n\n", encoding="utf-8")
        return path

    def test_segments_cache_and_seek_query(self, tmp_path: Path):
        source_path = self._long_source(tmp_path / "long.conllu")
        cache_path = tmp_path / "index.json"
        source, cache, reused = build_or_load_cache("L", source_path, cache_path)
        assert reused is False
        assert cache["sentence_count"] == 60
        assert len(cache["segments"]) == 3
        assert [segment["par_display"] for segment in cache["segments"]] == ["L-p1", "L-p2", "L-q1"]

        _source2, _cache2, reused_second = build_or_load_cache("L", source_path, cache_path)
        assert reused_second is True

        queried = query_cached_sentence(source_path, cache, 45)
        assert queried["sent_id"] == "L-046"
        assert queried["block"] == source.sentence(45).block
        assert "L-E" not in queried["block"]  # ordinary continuation, marker lives at sentence 40

        marker_query = query_cached_sentence(source_path, cache, 40)
        assert "# newdoc id = L-E" in marker_query["block"]
        assert "# newpar id = L-q1" in marker_query["block"]
        json.loads(cache_path.read_text(encoding="utf-8"))


class TestHandoff:
    def _project(self, tmp_path: Path):
        sources = tmp_path / "sources"
        sources.mkdir()
        (sources / "A.conllu").write_text(EXTENDED_A, encoding="utf-8")
        (sources / "B.conllu").write_text(EXTENDED_B, encoding="utf-8")
        archive = SourceArchive.from_files({"A": sources / "A.conllu", "B": sources / "B.conllu"})
        return archive

    def _sessions(self, tmp_path: Path, archive: SourceArchive):
        jia_initial = [SelectionItem("A", 1), SelectionItem("B", 0), SelectionItem("A", 2), SelectionItem("A", 3)]
        yi_initial = [SelectionItem("A", 1), SelectionItem("A", 2), SelectionItem("A", 4), SelectionItem("A", 3)]
        jia = HandoffSession(archive, "jia", tmp_path / "jia", 2, jia_initial)
        yi = HandoffSession(archive, "yi", tmp_path / "yi", 3, yi_initial)
        return jia, yi, jia_initial, yi_initial

    def test_publish_signs_prefix_and_restore_matches_v1(self, tmp_path: Path):
        archive = self._project(tmp_path)
        jia, yi, jia_initial, yi_initial = self._sessions(tmp_path, archive)
        jia_build = jia.publish()
        yi_build = yi.publish()
        assert len(jia_build.blocks) == 4 and len(yi_build.blocks) == 4
        assert jia.signature.prefix_length == 2
        prefix_text = jia.prefix_path.read_text(encoding="utf-8")
        assert jia.v1_path.read_text(encoding="utf-8").startswith(prefix_text)

        y = SelectionItem("A", 5)
        jia_replace = [SelectionItem("A", 1), SelectionItem("B", 0), y, SelectionItem("A", 3)]
        yi_replace = [SelectionItem("A", 1), SelectionItem("A", 2), SelectionItem("A", 4), y]

        jia_result = jia.apply_revision(jia_replace, "replace_middle")
        yi_result = yi.apply_revision(yi_replace, "replace_middle")
        assert jia_result.equivalence["equal"]
        assert yi_result.equivalence["equal"]
        assert verify_build(jia_result.build)["ok"]
        assert verify_build(yi_result.build)["ok"]

        jia_restore = jia.restore_initial("restore")
        yi_restore = yi.restore_initial("restore")
        assert jia_restore.build.text == jia.v1_path.read_text(encoding="utf-8")
        assert yi_restore.build.text == yi.v1_path.read_text(encoding="utf-8")
        assert jia_restore.equivalence["equal"]
        assert yi_restore.equivalence["equal"]

    def test_cross_target_same_sentence_boundary_rule(self, tmp_path: Path):
        archive = self._project(tmp_path)
        jia, yi, _j0, _y0 = self._sessions(tmp_path, archive)
        jia.publish()
        yi.publish()
        y = SelectionItem("A", 5)
        jia_replace = [SelectionItem("A", 1), SelectionItem("B", 0), y, SelectionItem("A", 3)]
        yi_replace = [SelectionItem("A", 1), SelectionItem("A", 2), SelectionItem("A", 4), y]

        jia_result = jia.apply_revision(jia_replace, "replace_middle")
        yi_result = yi.apply_revision(yi_replace, "replace_middle")

        jia_y = jia_result.build.blocks[2]
        yi_y = yi_result.build.blocks[3]
        jia_y_scope = [a.raw for a in jia_y.plan.actions if a.action in ("kept", "injected")]
        yi_y_scope = [a.raw for a in yi_y.plan.actions if a.action in ("kept", "injected")]
        # Jia's prefix ends in source B's D/p1, so Y (shared source A's other
        # document E) needs a freshly re-issued newdoc from A's E marker.
        assert jia_y_scope == ["# newdoc id = E", "# newpar id = q1"]
        assert [a.anchor.as_list() for a in jia_y.plan.actions if a.action == "injected"] == [
            ["A", 4, 0],
            ["A", 4, 1],
        ]
        # Yi's signed prefix already ends in A's E/q1: the same Y is a plain
        # same-paragraph continuation and must not receive any extra boundary.
        assert yi_y_scope == []
        assert yi_y.text == archive.get("A").sentence(5).block

    def test_frozen_prefix_change_halts_only_that_handoff(self, tmp_path: Path):
        archive = self._project(tmp_path)
        jia, yi, _j0, _y0 = self._sessions(tmp_path, archive)
        jia.publish()
        yi.publish()
        jia_current_before = jia.current_path.read_text(encoding="utf-8")

        with pytest.raises(HandoffHalted) as excinfo:
            jia.apply_revision(
                [SelectionItem("A", 2), SelectionItem("B", 0), SelectionItem("A", 2), SelectionItem("A", 3)],
                "illegal",
            )
        assert excinfo.value.code == "boundary_inside_frozen_prefix"
        assert jia.current_path.read_text(encoding="utf-8") == jia_current_before
        assert not (jia.products_dir / "jia.illegal.conllu").exists()

        # The other reader's handoff is unaffected.
        y = SelectionItem("A", 5)
        yi_result = yi.apply_revision(
            [SelectionItem("A", 1), SelectionItem("A", 2), SelectionItem("A", 4), y],
            "replace_middle",
        )
        assert yi_result.equivalence["equal"]

    def test_pending_revision_halts_handoff_with_record(self, tmp_path: Path):
        archive = self._project(tmp_path)
        jia, _yi, _j0, _y0 = self._sessions(tmp_path, archive)
        jia.publish()
        dup_source = tmp_path / "sources" / "DUP.conllu"
        dup_source.write_text(
            "# sent_id = SAME\n1\tx\tx\tX\t_\t_\t0\troot\t_\t_\n\n"
            "# sent_id = SAME\n1\ty\ty\tY\t_\t_\t0\troot\t_\t_\n",
            encoding="utf-8",
        )
        archive.add_text("DUP", dup_source.read_text(encoding="utf-8"), path=str(dup_source))
        bad = [SelectionItem("DUP", sent_id="SAME")] + jia.initial_items[1:]
        with pytest.raises(HandoffHalted) as excinfo:
            jia.apply_revision(bad, "ambiguous")
        assert excinfo.value.code == "pending_verification"
        assert any(issue["code"] == "ambiguous_source_range" for issue in excinfo.value.details["issues"])

    def test_resume_from_confirmed_checkpoint_on_disk(self, tmp_path: Path):
        archive = self._project(tmp_path)
        jia, _yi, jia_initial, _y0 = self._sessions(tmp_path, archive)
        jia.publish()
        y = SelectionItem("A", 5)
        jia_replace = [SelectionItem("A", 1), SelectionItem("B", 0), y, SelectionItem("A", 3)]
        jia.apply_revision(jia_replace, "replace_middle")
        jia.restore_initial("restore")

        # A fresh session object resumes solely from the persisted breakpoint.
        resumed = HandoffSession(archive, "jia", tmp_path / "jia", 2, jia_initial)
        result = resumed.apply_revision(jia_replace, "replace_again")
        assert result.equivalence["equal"]
        assert result.context["prefix_intact_in_current_product"] is True
        assert (resumed.products_dir / "jia.replace_again.conllu").exists()


class TestScenarioAndCli:
    def test_run_demo_writes_all_artifacts_and_passes(self, tmp_path: Path):
        report = run_demo(tmp_path)
        assert report["all_passed"] is True
        assert (tmp_path / "demo_report.json").exists()
        for relative in (
            "sample/products/jia.conllu",
            "sample/products/yi.conllu",
            "sample/ledger/jia.ledger.json",
            "sample/ledger/yi.ledger.json",
            "handoff/handoff_report.json",
            "pending/pending.json",
            "cache/cache_report.json",
            "cache/long_A.index.json",
        ):
            assert (tmp_path / relative).exists(), relative
        handoff_report = json.loads((tmp_path / "handoff" / "handoff_report.json").read_text(encoding="utf-8"))
        assert handoff_report["all_passed"] is True
        assert handoff_report["halt_demo"]["status"] == "halted"
        pending = json.loads((tmp_path / "pending" / "pending.json").read_text(encoding="utf-8"))
        codes = {record["code"] for record in pending["pending"]}
        assert {"ambiguous_source_range", "missing_ancestor_marker"} <= codes

    def test_cli_build_multi_reader_sheet(self, tmp_path: Path):
        project = tmp_path / "proj"
        sources = project / "sources"
        sources.mkdir(parents=True)
        (sources / "A.conllu").write_text(A_CANONICAL, encoding="utf-8")
        (sources / "B.conllu").write_text(B_CANONICAL, encoding="utf-8")
        sheet = {
            "sources": {"A": "sources/A.conllu", "B": "sources/B.conllu"},
            "readers": {
                "jia": {"selection": [{"source": "A", "sentence_index": 1}, {"source": "B", "sentence_index": 0}]},
            },
        }
        sheet_path = project / "review_sheet.json"
        sheet_path.write_text(json.dumps(sheet), encoding="utf-8")
        exit_code = cli_main(["build", "--sheet", str(sheet_path), "--reader", "jia"])
        assert exit_code == 0
        product = project / "products" / "jia.conllu"
        assert product.exists()
        parsed = conllu.parse(product.read_text(encoding="utf-8"))
        assert [s.metadata["sent_id"] for s in parsed] == ["A-2", "B-1"]

    def test_module_entrypoint_and_shim(self):
        root = Path(__file__).resolve().parent.parent
        result = subprocess.run(
            [sys.executable, "-m", "spotcheck", "--help"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0
        assert "demo" in result.stdout

        import conllu.spotcheck as shim

        assert hasattr(shim, "HandoffSession") and hasattr(shim, "build_product")
