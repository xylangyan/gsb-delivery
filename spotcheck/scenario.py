"""End-to-end canonical scenario runner.

Produces the concrete deliverable tree under an output root:

* ``sample/``  - the exact A/B small sample from the task brief (Jia 3 picks,
  Yi 2 picks), both CoNLL-U products, source ledgers and verification reports;
* ``handoff/`` - signed prefixes, replace-middle then restore updates for both
  readers, the cross-target same-sentence boundary contrast and a frozen-prefix
  halt demonstration;
* ``pending/`` - ambiguous sent_id and missing-ancestor verification records;
* ``cache/``  - long-file scope-segment index cache with seek-based query.
"""

from __future__ import annotations

import json
import pathlib
import typing as T

from .builder import build_product
from .handoff import HandoffHalted, HandoffSession
from .ledger import attribution_index, markers_from_unselected_sentences, write_ledger
from .model import SelectionItem
from .source import SourceArchive, build_or_load_cache, query_cached_sentence
from .verify import verify_build

SAMPLE_A = """\
# newdoc id = D
# newpar id = p1
# sent_id = A-1
# text = 小样源A第1句：D文档p1段首
1\t这\t这\tPRON\t_\tCase=Nom\t2\tnsubj\t2:nsubj\t_
2\t是\t是\tAUX\t_\tMood=Ind\t0\troot\t0:root\t_
3\t第一\t第一\tNUM\t_\tNumType=Card\t4\tnummod\t4:nummod\t_
4\t句\t句\tNOUN\t_\t_\t2\tccomp\t2:ccomp\t_
5\t。\t。\tPUNCT\t_\t_\t2\tpunct\t2:punct\t_

# sent_id = A-2
# text = 小样源A第2句：继承D/p1，无作用域标记
1\t它\t它\tPRON\t_\tCase=Nom\t2\tnsubj\t2:nsubj\t_
2\t继承\t继承\tVERB\t_\tMood=Ind\t0\troot\t0:root\t_
3\t同\t同\tDET\t_\t_\t4\tdet\t4:det\t_
4\t段\t段\tNOUN\t_\t_\t2\tobj\t2:obj\t_
5\t落\t落\tPART\t_\t_\t2\tadvmod\t2:advmod\t_
6\t。\t。\tPUNCT\t_\t_\t2\tpunct\t2:punct\t_

# newpar id = p2
# sent_id = A-3
# text = 小样源A第3句：换到p2段
1\t第3\t第3\tNUM\t_\tNumType=Ord\t2\tnummod\t2:nummod\t_
2\t句\t句\tNOUN\t_\t_\t0\troot\t0:root\t_
3\t换段\t换段\tVERB\t_\t_\t2\tdep\t2:dep\t_
4\t。\t。\tPUNCT\t_\t_\t2\tpunct\t2:punct\t_
"""

SAMPLE_B = """\
# newdoc id = D
# newpar id = p1
# sent_id = B-1
# text = 小样源B第1句：显示名同样是D/p1，但原范围与A不同
1\t另\t另\tDET\t_\t_\t2\tdet\t2:det\t_
2\t外\t外\tNOUN\t_\t_\t0\troot\t0:root\t_
3\t范围\t范围\tNOUN\t_\t_\t2\tdep\t2:dep\t_
4\t。\t。\tPUNCT\t_\t_\t2\tpunct\t2:punct\t_
"""

HANDOFF_A = """\
# newdoc id = D
# newpar id = p1
# sent_id = H-A-1
# text = 交接共享源A：D/p1段首（已批准祖先标记句）
1\t甲\t甲\tPRON\t_\t_\t2\tnsubj\t2:nsubj\t_
2\t源\t源\tNOUN\t_\t_\t0\troot\t0:root\t_
3\t。\t。\tPUNCT\t_\t_\t2\tpunct\t2:punct\t_

# sent_id = H-A-2
# text = 同一批准原句 APPROVED：A第2句，D/p1同段继续
1\t批\t批\tVERB\t_\t_\t0\troot\t0:root\t_
2\t准\t准\tVERB\t_\t_\t1\tcompound\t1:compound\t_
3\t句\t句\tNOUN\t_\t_\t1\tobj\t1:obj\t_
4\t。\t。\tPUNCT\t_\t_\t1\tpunct\t1:punct\t_

# newpar id = p2
# sent_id = H-A-3
# text = A第3句：D文档内换p2
1\t换\t换\tVERB\t_\t_\t0\troot\t0:root\t_
2\t段\t段\tNOUN\t_\t_\t1\tobj\t1:obj\t_
3\t。\t。\tPUNCT\t_\t_\t1\tpunct\t1:punct\t_

# sent_id = H-A-4
# text = A第4句：D/p2普通同段句
1\t普\t普\tADJ\t_\t_\t2\tamod\t2:amod\t_
2\t通\t通\tADJ\t_\t_\t0\troot\t0:root\t_
3\t句\t句\tNOUN\t_\t_\t2\tdep\t2:dep\t_
4\t。\t。\tPUNCT\t_\t_\t2\tpunct\t2:punct\t_

# newdoc id = E
# newpar id = q1
# sent_id = H-A-5
# text = 共享源A的另一原文档E：q1段首
1\t另\t另\tDET\t_\t_\t2\tdet\t2:det\t_
2\t文\t文\tNOUN\t_\t_\t0\troot\t0:root\t_
3\t档\t档\tNOUN\t_\t_\t2\tcompound\t2:compound\t_
4\t。\t。\tPUNCT\t_\t_\t2\tpunct\t2:punct\t_

# sent_id = H-A-6
# text = 同一更替原句Y：E/q1普通同段继续句
1\t更\t更\tADV\t_\t_\t2\tadvmod\t2:advmod\t_
2\t替\t替\tVERB\t_\t_\t0\troot\t0:root\t_
3\t句\t句\tNOUN\t_\t_\t2\tobj\t2:obj\t_
4\t。\t。\tPUNCT\t_\t_\t2\tpunct\t2:punct\t_
"""

HANDOFF_B = """\
# newdoc id = D
# newpar id = p1
# sent_id = H-B-1
# text = 交接源B：显示名D/p1，原范围独立于A
1\t乙\t乙\tPRON\t_\t_\t2\tnsubj\t2:nsubj\t_
2\t源\t源\tNOUN\t_\t_\t0\troot\t0:root\t_
3\t。\t。\tPUNCT\t_\t_\t2\tpunct\t2:punct\t_
"""

AMBIGUOUS_SOURCE = """\
# newdoc id = X
# newpar id = x1
# sent_id = DUP-ID
# text = 重复sent_id的第一处原范围
1\t一\t一\tNUM\t_\t_\t0\troot\t_\t_

# newpar id = x2
# sent_id = DUP-ID
# text = 重复sent_id的第二处原范围
1\t二\t二\tNUM\t_\t_\t0\troot\t_\t_
"""

ORPHAN_SOURCE = """\
# newpar id = orphan-p
# sent_id = ORPHAN-1
# text = 缺少newdoc祖先的句子（文件直接从段落标记开始）
1\t孤\t孤\tADJ\t_\t_\t0\troot\t_\t_

# sent_id = ORPHAN-2
# text = 继承该段落但仍无文档锚点的已批准句
1\t儿\t儿\tNOUN\t_\t_\t0\troot\t_\t_
"""


def _write(path: pathlib.Path, content: str) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _json(path: pathlib.Path, data: T.Any) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def _scope_raw_lines(build) -> T.Dict[int, T.List[str]]:
    result: T.Dict[int, T.List[str]] = {}
    for block in build.blocks:
        result[block.position] = [
            action.raw for action in block.plan.actions if action.action in ("kept", "injected")
        ]
    return result


def run_sample(out_root: pathlib.Path) -> dict:
    sample_dir = out_root / "sample"
    sources_dir = sample_dir / "sources"
    products_dir = sample_dir / "products"
    ledger_dir = sample_dir / "ledger"
    _write(sources_dir / "A.conllu", SAMPLE_A)
    _write(sources_dir / "B.conllu", SAMPLE_B)

    jia_selection = [SelectionItem("A", 1), SelectionItem("B", 0), SelectionItem("A", 2)]
    yi_selection = [SelectionItem("A", 1), SelectionItem("A", 2)]
    sheet = {
        "schema": "gsb-spotcheck-review-sheet/1",
        "sources": {"A": "sources/A.conllu", "B": "sources/B.conllu"},
        "readers": {
            "jia": {"description": "甲：A第2句、B第1句、A第3句", "selection": [item.to_dict() for item in jia_selection]},
            "yi": {"description": "乙：A第2句、A第3句", "selection": [item.to_dict() for item in yi_selection]},
        },
    }
    _json(sample_dir / "review_sheet.json", sheet)

    archive = SourceArchive.from_files({"A": sources_dir / "A.conllu", "B": sources_dir / "B.conllu"})
    report: T.Dict[str, T.Any] = {"readers": {}}
    checks: T.List[dict] = []

    builds = {}
    for reader_id, selection in (("jia", jia_selection), ("yi", yi_selection)):
        build = build_product(archive, selection, reader_id)
        builds[reader_id] = build
        product_path = products_dir / f"{reader_id}.conllu"
        ledger_path = ledger_dir / f"{reader_id}.ledger.json"
        _write(product_path, build.text)
        write_ledger(build, ledger_path, sources_meta=archive.meta())
        verification = verify_build(build)
        audit = {
            "borrowed_markers_from_unselected_sentences": markers_from_unselected_sentences(build),
            "attribution": attribution_index(build),
        }
        _json(ledger_dir / f"{reader_id}.audit.json", audit)
        _json(ledger_dir / f"{reader_id}.verification.json", verification)
        report["readers"][reader_id] = {
            "product": str(product_path.relative_to(out_root)),
            "ledger": str(ledger_path.relative_to(out_root)),
            "verification_ok": verification["ok"],
            "verification": verification,
            "emitted_scope_lines": {str(key): value for key, value in _scope_raw_lines(build).items()},
            "borrowed_count": len(audit["borrowed_markers_from_unselected_sentences"]),
            "issues": [issue.to_dict() for issue in build.issues],
        }
        checks.append({"name": f"{reader_id}_conllu_readback", "ok": verification["ok"]})
        checks.append({"name": f"{reader_id}_no_issues", "ok": not build.issues})

    jia_scopes = _scope_raw_lines(builds["jia"])
    yi_scopes = _scope_raw_lines(builds["yi"])

    expected_jia = {
        0: ["# newdoc id = D", "# newpar id = p1"],
        1: ["# newdoc id = D", "# newpar id = p1"],
        2: ["# newdoc id = D", "# newpar id = p2"],
    }
    expected_yi = {
        0: ["# newdoc id = D", "# newpar id = p1"],
        1: ["# newpar id = p2"],
    }
    checks.append({"name": "jia_three_ranges_correct_markers", "ok": jia_scopes == expected_jia})
    checks.append({"name": "yi_only_paragraph_switch_at_second", "ok": yi_scopes == expected_yi})
    jia_borrowed = markers_from_unselected_sentences(builds["jia"])
    jia_borrowed_ok = bool(jia_borrowed) and all(
        item["anchor"]["source"] == "A" and item["anchor"]["sentence_index"] == 0
        for item in jia_borrowed
    )
    checks.append(
        {
            "name": "jia_markers_borrowed_from_unselected_A_sentence_1",
            "ok": jia_borrowed_ok,
            "detail": [
                {"position": item["output_position"], "kind": item["kind"], "anchor": item["anchor"]}
                for item in jia_borrowed
            ],
        }
    )
    report["checks"] = checks
    report["all_passed"] = all(check["ok"] for check in checks)
    return report


def run_handoff(out_root: pathlib.Path) -> dict:
    handoff_dir = out_root / "handoff"
    project_sources = handoff_dir / "project" / "sources"
    sheets_dir = handoff_dir / "project" / "sheets"
    run_dir = handoff_dir / "run"
    _write(project_sources / "A.conllu", HANDOFF_A)
    _write(project_sources / "B.conllu", HANDOFF_B)

    jia_initial = [SelectionItem("A", 1), SelectionItem("B", 0), SelectionItem("A", 2), SelectionItem("A", 3)]
    yi_initial = [SelectionItem("A", 1), SelectionItem("A", 2), SelectionItem("A", 4), SelectionItem("A", 3)]
    y_sentence = SelectionItem("A", 5)
    jia_replace = [SelectionItem("A", 1), SelectionItem("B", 0), y_sentence, SelectionItem("A", 3)]
    yi_replace = [SelectionItem("A", 1), SelectionItem("A", 2), SelectionItem("A", 4), y_sentence]

    sheet_files = {
        "jia_initial.json": {"product": "jia", "prefix_length": 2, "selection": [i.to_dict() for i in jia_initial]},
        "yi_initial.json": {"product": "yi", "prefix_length": 3, "selection": [i.to_dict() for i in yi_initial]},
        "jia_replace_middle.json": {
            "product": "jia",
            "revision": "replace_middle",
            "selection": [i.to_dict() for i in jia_replace],
        },
        "yi_replace_middle.json": {
            "product": "yi",
            "revision": "replace_middle",
            "selection": [i.to_dict() for i in yi_replace],
        },
    }
    for filename, payload in sheet_files.items():
        _json(sheets_dir / filename, payload)

    archive = SourceArchive.from_files({"A": project_sources / "A.conllu", "B": project_sources / "B.conllu"})
    sessions = {
        "jia": HandoffSession(archive, "jia", run_dir / "jia", prefix_length=2, initial_items=jia_initial),
        "yi": HandoffSession(archive, "yi", run_dir / "yi", prefix_length=3, initial_items=yi_initial),
    }
    report: T.Dict[str, T.Any] = {"products": {}}
    checks: T.List[dict] = []

    for reader_id, session, replacement, y_position in (
        ("jia", sessions["jia"], jia_replace, 2),
        ("yi", sessions["yi"], yi_replace, 3),
    ):
        session.publish()
        replace_result = session.apply_revision(replacement, "replace_middle")
        restore_result = session.restore_initial("restore_old_sentence")
        v1_text = session.v1_path.read_text(encoding="utf-8")
        restored_matches_v1 = restore_result.build.text == v1_text
        replace_verify = verify_build(replace_result.build)

        y_block = replace_result.build.blocks[y_position]
        y_scope_raw = [action.raw for action in y_block.plan.actions if action.action in ("kept", "injected")]
        y_anchors = [
            action.anchor.as_list()
            for action in y_block.plan.actions
            if action.action in ("kept", "injected")
        ]

        report["products"][reader_id] = {
            "prefix_signature": session.signature.to_dict() if session.signature else None,
            "published_product": str(session.v1_path.relative_to(out_root)),
            "replace_output": str(replace_result.output_path.relative_to(out_root)),
            "restore_output": str(restore_result.output_path.relative_to(out_root)),
            "replace_equivalence_with_full_reopen": replace_result.equivalence,
            "restore_byte_equals_published_v1": restored_matches_v1,
            "replace_conllu_readback_ok": replace_verify["ok"],
            "context_check": {
                "prefix_intact_in_current_product": replace_result.context["prefix_intact_in_current_product"],
                "breakpoint": replace_result.context["breakpoint"],
            },
            "same_sentence_Y_position": y_position,
            "Y_emitted_scope_lines": y_scope_raw,
            "Y_marker_anchors": y_anchors,
            "Y_block_text": y_block.text,
        }
        checks.append({"name": f"{reader_id}_replace_equivalence", "ok": replace_result.equivalence["equal"]})
        checks.append({"name": f"{reader_id}_restore_matches_v1", "ok": restored_matches_v1})
        checks.append({"name": f"{reader_id}_replace_readback", "ok": replace_verify["ok"]})
        checks.append(
            {
                "name": f"{reader_id}_prefix_intact",
                "ok": replace_result.context["prefix_intact_in_current_product"],
            }
        )

    jia_y = report["products"]["jia"]["Y_emitted_scope_lines"]
    yi_y = report["products"]["yi"]["Y_emitted_scope_lines"]
    checks.append(
        {
            "name": "cross_target_same_sentence_boundary_difference",
            "ok": jia_y == ["# newdoc id = E", "# newpar id = q1"] and yi_y == [],
            "detail": {"jia_Y": jia_y, "yi_Y": yi_y},
        }
    )

    halt_record: T.Dict[str, T.Any] = {"attempt": "revision touching signed prefix position 0"}
    try:
        sessions["jia"].apply_revision(
            [SelectionItem("A", 2), SelectionItem("B", 0), SelectionItem("A", 2), SelectionItem("A", 3)],
            "illegal_prefix_change",
        )
        halt_record["status"] = "ERROR_NOT_HALTED"
        checks.append({"name": "frozen_prefix_change_halted", "ok": False})
    except HandoffHalted as error:
        halt_record = {
            "status": "halted",
            "product": error.product_id,
            "code": error.code,
            "message": str(error),
            "details": error.details,
            "artifacts_untouched": True,
        }
        checks.append({"name": "frozen_prefix_change_halted", "ok": error.code == "boundary_inside_frozen_prefix"})
    report["halt_demo"] = halt_record

    report["checks"] = checks
    report["all_passed"] = all(check["ok"] for check in checks)
    _json(handoff_dir / "handoff_report.json", report)
    return report


def run_pending(out_root: pathlib.Path) -> dict:
    pending_dir = out_root / "pending"
    sources_dir = pending_dir / "sources"
    _write(sources_dir / "ambiguous.conllu", AMBIGUOUS_SOURCE)
    _write(sources_dir / "orphan.conllu", ORPHAN_SOURCE)
    archive = SourceArchive.from_files(
        {"AMB": sources_dir / "ambiguous.conllu", "ORPHAN": sources_dir / "orphan.conllu"}
    )

    ambiguous_build = build_product(archive, [SelectionItem("AMB", sent_id="DUP-ID")], "pending-ambiguous")
    orphan_build = build_product(archive, [SelectionItem("ORPHAN", sentence_index=1)], "pending-orphan")

    pending_records = [issue.to_dict() for issue in ambiguous_build.issues] + [
        issue.to_dict() for issue in orphan_build.issues
    ]
    sheet = {
        "schema": "gsb-spotcheck-review-sheet/1",
        "sources": {"AMB": "sources/ambiguous.conllu", "ORPHAN": "sources/orphan.conllu"},
        "case_ambiguous_sent_id": [{"source": "AMB", "sent_id": "DUP-ID"}],
        "case_missing_ancestor": [{"source": "ORPHAN", "sentence_index": 1}],
    }
    _json(pending_dir / "sheet.json", sheet)
    report = {
        "schema": "gsb-spotcheck-pending/1",
        "pending": pending_records,
        "rule": "record for verification; never borrow markers from adjacent documents",
    }
    _json(pending_dir / "pending.json", report)
    codes = {record["code"] for record in pending_records}
    checks = [
        {"name": "ambiguous_duplicate_sent_id_recorded", "ok": "ambiguous_source_range" in codes},
        {"name": "missing_ancestor_recorded", "ok": "missing_ancestor_marker" in codes},
    ]
    report["checks"] = checks
    report["all_passed"] = all(check["ok"] for check in checks)
    return report


def _long_source_text(sentence_count: int = 120) -> str:
    blocks: T.List[str] = []
    for index in range(sentence_count):
        comments: T.List[str] = []
        if index == 0:
            comments = ["# newdoc id = LONG-D", "# newpar id = LONG-p1"]
        elif index == 40:
            comments = ["# newpar id = LONG-p2"]
        elif index == 80:
            comments = ["# newdoc id = LONG-E", "# newpar id = LONG-q1"]
        comments.append(f"# sent_id = LONG-{index + 1:03d}")
        comments.append(f"# text = 长档第{index + 1}句")
        rows = [
            f"1\t词{index + 1}\t词\tNOUN\t_\t_\t0\troot\t_\t_",
            f"2\t。\t。\tPUNCT\t_\t_\t1\tpunct\t1:punct\t_",
        ]
        blocks.append("\n".join(comments + rows))
    return "\n\n".join(blocks) + "\n\n"


def run_cache_demo(out_root: pathlib.Path) -> dict:
    cache_dir = out_root / "cache"
    source_path = cache_dir / "long_A.conllu"
    cache_path = cache_dir / "long_A.index.json"
    _write(source_path, _long_source_text())

    source, cache, _reused_first = build_or_load_cache("LONG", source_path, cache_path)
    _source2, _cached_second, cache_reused_second = build_or_load_cache("LONG", source_path, cache_path)

    query_index = 95
    queried = query_cached_sentence(source_path, cache, query_index)
    expected_block = source.sentence(query_index).block
    marker_query = query_cached_sentence(source_path, cache, 40)

    report = {
        "schema": "gsb-spotcheck-cache-demo/1",
        "source": str(source_path.relative_to(out_root)),
        "cache": str(cache_path.relative_to(out_root)),
        "sentence_count": cache["sentence_count"],
        "segment_count": len(cache["segments"]),
        "segments": cache["segments"],
        "cache_reuse_second_build": cache_reused_second,
        "query_without_replay": {
            "sentence_index": query_index,
            "sent_id": queried["sent_id"],
            "matches_indexed_block": queried["block"] == expected_block,
            "byte_span": [queried["byte_start"], queried["byte_end"]],
        },
        "scope_change_query_index_40": {
            "sent_id": marker_query["sent_id"],
            "first_scope_lines": [line for line in marker_query["block"].split("\n") if line.startswith("# new")],
        },
    }
    checks = [
        {"name": "cache_built", "ok": cache["sentence_count"] == 120},
        {"name": "three_scope_segments", "ok": len(cache["segments"]) == 3},
        {"name": "cache_reused", "ok": cache_reused_second is True},
        {"name": "seek_query_matches_block", "ok": report["query_without_replay"]["matches_indexed_block"]},
        {
            "name": "query_finds_p2_marker",
            "ok": report["scope_change_query_index_40"]["first_scope_lines"] == ["# newpar id = LONG-p2"],
        },
    ]
    report["checks"] = checks
    report["all_passed"] = all(check["ok"] for check in checks)
    _json(cache_dir / "cache_report.json", report)
    return report


def run_demo(out_root: T.Union[str, pathlib.Path] = None) -> dict:
    root = pathlib.Path(out_root) if out_root else pathlib.Path(__file__).resolve().parent.parent / "deliverables"
    root.mkdir(parents=True, exist_ok=True)
    sample_report = run_sample(root)
    handoff_report = run_handoff(root)
    pending_report = run_pending(root)
    cache_report = run_cache_demo(root)

    demo_report = {
        "schema": "gsb-spotcheck-demo-report/1",
        "out_root": str(root),
        "sample": {"all_passed": sample_report["all_passed"], "checks": sample_report["checks"]},
        "handoff": {"all_passed": handoff_report["all_passed"], "checks": handoff_report["checks"]},
        "pending": {"all_passed": pending_report["all_passed"], "checks": pending_report["checks"]},
        "cache": {"all_passed": cache_report["all_passed"], "checks": cache_report["checks"]},
    }
    demo_report["all_passed"] = all(
        part["all_passed"] for part in (sample_report, handoff_report, pending_report, cache_report)
    )
    _json(root / "demo_report.json", demo_report)
    return demo_report


def main(argv: T.Optional[T.Sequence[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="CoNLL-U spot-check assembly scenario")
    parser.add_argument("--out", default=None, help="output root (default: <workspace>/deliverables)")
    args = parser.parse_args(argv)
    report = run_demo(args.out)
    for section in ("sample", "handoff", "pending", "cache"):
        print(f"[{section}] passed={report[section]['all_passed']}")
        for check in report[section]["checks"]:
            if not check["ok"]:
                print(f"  FAIL {check['name']}: {check.get('detail', '')}")
    print(f"ALL_PASSED={report['all_passed']}")
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
