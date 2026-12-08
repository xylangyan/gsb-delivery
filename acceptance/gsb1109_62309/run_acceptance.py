#!/usr/bin/env python3
"""Acceptance scenario for GSB1109-PERSONAL-62309.

This script executes the full assembly-handover narrative from the task
statement and checks every acceptance clause with real DXF handles and a
fresh-process reopen audit:

1. One source group is fanned out to two target pages with complete ordered
   membership and page-local forward/back links.
2. A partially overlapping selection is handed to the same page: each source
   member is pasted once, while both source groups remain independent target
   groups.
3. Pre-existing same-named groups and same-appearance entities stay outside
   the handover.
4. A reopened product keeps page-local entities, group order and links.
5. A page that suffered a mid-delivery resource/link failure is restored to
   its error-free archived version; the later re-delivery adds only the
   verifiable increment; healthy other pages are not rebuilt.
6. Performance on a target with 100,000 existing entities: new traced peak
   below 64 MiB and three consecutive same-page assemblies cost at most twice
   one independent cold assembly; repeated one-shot calls do not re-read the
   full target graph.

Run with the repository virtual environment:

    .venv/bin/python acceptance/gsb1109_62309/run_acceptance.py --keep

Exit code 0 means every check passed.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import tracemalloc
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC = REPO_ROOT / "src"
if SRC.is_dir() and str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import ezdxf  # noqa: E402
from ezdxf.assembly import (  # noqa: E402
    AssemblySession,
    HandoverArchive,
    audit_handover_file,
    handover,
    select_source,
)

MI = 1024 * 1024
LIMIT_NEW_PEAK = 64 * MI
RATIO_LIMIT = 2.0

CLI_AUDIT = Path(__file__).resolve().parent / "reopen_audit_cli.py"


class Recorder:
    def __init__(self) -> None:
        self.checks: list[dict] = []
        self.timings: dict[str, float] = {}
        self.metrics: dict[str, object] = {}

    def check(self, name: str, condition: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "passed": bool(condition), "detail": detail})
        status = "PASS" if condition else "FAIL"
        print(f"[{status}] {name}" + (f" -- {detail}" if detail else ""))
        return bool(condition)

    @property
    def failed(self) -> list[dict]:
        return [c for c in self.checks if not c["passed"]]


def run_subprocess_audit(dxf: Path, archive: Path, rec: Recorder, label: str) -> dict:
    proc = subprocess.run(
        [sys.executable, str(CLI_AUDIT), str(dxf), "--archive", str(archive)],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if proc.returncode != 0:
        rec.check(
            f"subprocess reopen audit ({label})",
            False,
            f"exit={proc.returncode} stderr={proc.stderr[-800:]}",
        )
        return {}
    try:
        report = json.loads(proc.stdout)
    except json.JSONDecodeError:
        rec.check(
            f"subprocess reopen audit ({label})",
            False,
            f"non-JSON stdout: {proc.stdout[-400:]}",
        )
        return {}
    ok = bool(report.get("ok"))
    detail = (
        f"audit_errors={report.get('audit_error_count')} "
        f"dangling={len(report.get('dangling_reactors', []))} "
        f"cross_page={len(report.get('cross_page_reactors', []))} "
        f"cross_layout_groups={len(report.get('cross_layout_groups', []))}"
    )
    rec.check(f"subprocess reopen audit ({label})", ok, detail)
    for page, page_report in report.get("pages", {}).items():
        rec.check(
            f"manifest page {page} verified after reopen ({label})",
            bool(page_report.get("ok")),
            "; ".join(page_report.get("errors", []))[:500],
        )
    return report


def build_source(work: Path) -> Path:
    source = ezdxf.new("R2010")
    source.layers.add("HANDOVER", color=3)
    model = source.modelspace()

    a1 = model.add_line((0, 0), (10, 0), dxfattribs={"layer": "HANDOVER"})
    shared = model.add_line((1, 1), (11, 1), dxfattribs={"layer": "HANDOVER"})
    a2 = model.add_circle((5, 5), 2.0, dxfattribs={"layer": "HANDOVER"})
    a3 = model.add_arc((5, 9), 1.5, 0, 180, dxfattribs={"layer": "HANDOVER"})
    b1 = model.add_line((20, 0), (30, 0), dxfattribs={"layer": "HANDOVER"})
    b2 = model.add_lwpolyline(
        [(0, 20), (5, 20), (5, 25), (0, 25)],
        dxfattribs={"layer": "HANDOVER"},
    )
    c1 = model.add_line((40, 40), (44, 40), dxfattribs={"layer": "HANDOVER"})
    c2 = model.add_circle((42, 42), 1.0, dxfattribs={"layer": "HANDOVER"})

    group_a = source.groups.new("SRC_GROUP_A", description="first source group")
    group_a.set_data([a1, shared, a2, a3])
    group_b = source.groups.new("SRC_GROUP_B", description="overlapping group")
    group_b.set_data([shared, b1, b2])
    group_c = source.groups.new("SRC_GROUP_C", description="later increment")
    group_c.set_data([c1, c2])

    path = work / "source.dxf"
    source.saveas(path)
    return path


def build_target(work: Path) -> tuple[Path, dict]:
    target = ezdxf.new("R2010")
    alpha = target.layouts.new("PAGE_ALPHA")
    beta = target.layouts.new("PAGE_BETA")

    # Pre-existing same-named group on the check page. It must never be merged.
    ex1 = alpha.add_line((-100, -100), (-90, -100))
    ex2 = alpha.add_circle((-80, -80), 1.0)
    fixture_group = target.groups.new("SRC_GROUP_A")
    fixture_group.set_data([ex1, ex2])
    fixture_handles = [entity.dxf.handle for entity in fixture_group]

    # Pre-existing same-appearance entity: identical geometry to source SHARED.
    lookalike = alpha.add_line((1, 1), (11, 1), dxfattribs={"layer": "0"})

    alpha.add_line((-50, 0), (-40, 0))
    beta.add_line((0, -50), (10, -50))
    beta.add_circle((30, -30), 2.0)

    path = work / "target.dxf"
    target.saveas(path)
    fixtures = {
        "fixture_group_handle": fixture_group.dxf.handle,
        "fixture_member_handles": fixture_handles,
        "lookalike_handle": lookalike.dxf.handle,
        "alpha_owner": alpha.block_record.dxf.handle,
        "beta_owner": beta.block_record.dxf.handle,
    }
    return path, fixtures


def functional_phase(work: Path, rec: Recorder) -> Path:
    print("\n=== Phase 1-4: functional handover narrative ===")
    source_path = build_source(work)
    target_path, fixtures = build_target(work)
    archive_dir = work / "archive"
    HandoverArchive.create(archive_dir)

    source_doc = ezdxf.readfile(source_path)
    sel_a = select_source(source_doc, group_names=["SRC_GROUP_A"])
    sel_b = select_source(source_doc, group_names=["SRC_GROUP_B"])
    sel_c = select_source(source_doc, group_names=["SRC_GROUP_C"])

    session = AssemblySession.open(target_path, archive_dir)

    # First delivery: same source group A to two target pages.
    r_alpha = session.assemble(sel_a, "PAGE_ALPHA", delivery_id="fanout-alpha")
    r_beta = session.assemble(sel_a, "PAGE_BETA", delivery_id="fanout-beta")
    session.save()

    a_binding = r_alpha.group_bindings[0]
    b_binding = r_beta.group_bindings[0]
    rec.check(
        "fan-out alpha keeps all 4 ordered members",
        [m.source_handle for m in a_binding.members]
        == [e.dxf.handle for e in source_doc.groups.get("SRC_GROUP_A")]
        and len(a_binding.members) == 4,
        f"alpha group={a_binding.target_name}({a_binding.target_handle}) "
        f"order={[m.target_handle for m in a_binding.members]}",
    )
    rec.check(
        "fan-out beta keeps all 4 ordered members",
        [m.source_handle for m in b_binding.members]
        == [e.dxf.handle for e in source_doc.groups.get("SRC_GROUP_A")]
        and len(b_binding.members) == 4,
        f"beta group={b_binding.target_name}({b_binding.target_handle}) "
        f"order={[m.target_handle for m in b_binding.members]}",
    )
    rec.check(
        "same-named pre-existing group is not reused on alpha",
        a_binding.target_name != "SRC_GROUP_A"
        and a_binding.target_handle != fixtures["fixture_group_handle"],
        f"handover alpha name={a_binding.target_name}",
    )
    rec.check(
        "two pages get distinct target copies of the shared source member",
        a_binding.members[1].target_handle != b_binding.members[1].target_handle
        and a_binding.members[1].source_handle == b_binding.members[1].source_handle,
        f"shared alpha={a_binding.members[1].target_handle} "
        f"beta={b_binding.members[1].target_handle}",
    )

    alpha_layout = session.doc.layouts.get("PAGE_ALPHA")
    beta_layout = session.doc.layouts.get("PAGE_BETA")
    alpha_owner = alpha_layout.block_record.dxf.handle
    beta_owner = beta_layout.block_record.dxf.handle
    rec.check(
        "alpha group members all owned by PAGE_ALPHA",
        all(
            session.doc.entitydb.get(m.target_handle).dxf.owner == alpha_owner
            for m in a_binding.members
        ),
    )
    rec.check(
        "beta group members all owned by PAGE_BETA",
        all(
            session.doc.entitydb.get(m.target_handle).dxf.owner == beta_owner
            for m in b_binding.members
        ),
    )
    rec.check(
        "alpha forward order equals group data order",
        [e.dxf.handle for e in session.doc.groups.get(a_binding.target_name)]
        == [m.target_handle for m in a_binding.members],
    )
    rec.check(
        "beta forward order equals group data order",
        [e.dxf.handle for e in session.doc.groups.get(b_binding.target_name)]
        == [m.target_handle for m in b_binding.members],
    )
    rec.check(
        "alpha members have back reactor to alpha handover group only on this page",
        all(
            a_binding.target_handle in entity.reactors
            and not _links_other_page(session.doc, entity, alpha_owner)
            for m in a_binding.members
            for entity in [session.doc.entitydb.get(m.target_handle)]
        ),
    )
    rec.check(
        "beta members have back reactor to beta handover group",
        all(
            b_binding.target_handle in entity.reactors
            for m in b_binding.members
            for entity in [session.doc.entitydb.get(m.target_handle)]
        ),
    )

    # Second delivery: partially overlapping group B to the same alpha page.
    r_overlap = session.assemble(sel_b, "PAGE_ALPHA", delivery_id="overlap-alpha-b")
    session.save()
    ob = r_overlap.group_bindings[0]
    shared_alpha_handle = a_binding.members[1].target_handle
    shared_in_b = ob.members[0]
    source_group_b = source_doc.groups.get("SRC_GROUP_B")
    b_only_source_handles = [
        entity.dxf.handle
        for entity in source_group_b
        if entity.dxf.handle != a_binding.members[1].source_handle
    ]
    rec.check(
        "overlap delivery copies only the 2 new B-only members",
        len(r_overlap.new_members) == 2
        and {m.source_handle for m in r_overlap.new_members}
        == set(b_only_source_handles)
        and shared_alpha_handle not in {m.target_handle for m in r_overlap.new_members},
        f"new={[m.target_handle for m in r_overlap.new_members]} "
        f"reused={[m.target_handle for m in r_overlap.reused_members]}",
    )
    rec.check(
        "shared original member is reused exactly once on the page",
        shared_in_b.reused
        and shared_in_b.target_handle == shared_alpha_handle
        and len(
            [
                m
                for g in r_overlap.manifest.groups
                for m in g.members
                if m.source_handle == a_binding.members[1].source_handle
            ]
        )
        == 2,
        f"shared target={shared_in_b.target_handle}",
    )
    shared_entity = session.doc.entitydb.get(shared_alpha_handle)
    rec.check(
        "shared entity carries reactors to both independent target groups",
        a_binding.target_handle in shared_entity.reactors
        and ob.target_handle in shared_entity.reactors
        and a_binding.target_handle != ob.target_handle,
        f"reactors={sorted(shared_entity.reactors.get())}",
    )
    rec.check(
        "overlap group B has ordered members [SHARED, B1, B2]",
        [m.target_handle for m in ob.members]
        == [shared_alpha_handle] + [m.target_handle for m in r_overlap.new_members],
    )
    rec.check(
        "first group A stays independent and unchanged",
        [m.target_handle for m in a_binding.members]
        == [e.dxf.handle for e in session.doc.groups.get(a_binding.target_name)]
        and a_binding.target_handle in shared_entity.reactors,
    )

    # Hygiene: fixture same-name group and look-alike untouched and excluded.
    fixture_group = session.doc.groups.get("SRC_GROUP_A")
    rec.check(
        "pre-existing same-named group keeps its original members and order",
        [e.dxf.handle for e in fixture_group] == fixtures["fixture_member_handles"],
        f"members={[e.dxf.handle for e in fixture_group]}",
    )
    lookalike = session.doc.entitydb.get(fixtures["lookalike_handle"])
    referenced_handles = {
        m.target_handle
        for manifest in (r_alpha.manifest, r_overlap.manifest, r_beta.manifest)
        for g in manifest.groups
        for m in g.members
    }
    rec.check(
        "same-appearance look-alike is not part of any handover group",
        lookalike is not None
        and lookalike.is_alive
        and lookalike.dxf.owner == fixtures["alpha_owner"]
        and fixtures["lookalike_handle"] not in referenced_handles
        and all(
            fixtures["lookalike_handle"] not in group
            for group in session.doc.groups.groups()
        ),
        f"lookalike={fixtures['lookalike_handle']}",
    )

    # Fresh-process reopen audit of the finished product.
    run_subprocess_audit(target_path, archive_dir, rec, "finished-product")

    reopened = ezdxf.readfile(target_path)
    fixture_after = reopened.groups.get("SRC_GROUP_A")
    rec.check(
        "reopened: fixture same-name group still has original members",
        [e.dxf.handle for e in fixture_after] == fixtures["fixture_member_handles"],
    )
    handover_group_alpha = reopened.entitydb.get(a_binding.target_handle)
    rec.check(
        "reopened: alpha handover group order is exactly the delivered order",
        [e.dxf.handle for e in handover_group_alpha]
        == [m.target_handle for m in a_binding.members],
    )
    handover_group_b = reopened.entitydb.get(ob.target_handle)
    rec.check(
        "reopened: overlap group order is exactly [SHARED, B1, B2]",
        [e.dxf.handle for e in handover_group_b]
        == [m.target_handle for m in ob.members],
    )

    incident_and_restore_phase(
        work, target_path, archive_dir, source_doc, sel_c, rec, fixtures
    )
    performance_phase(work, rec)
    return target_path


def _links_other_page(doc, entity, page_owner: str) -> bool:
    from ezdxf.assembly import _reactor_handles

    for handle in _reactor_handles(entity):
        target = doc.entitydb.get(handle)
        if target is not None and target.dxftype() == "GROUP":
            owners = {m.dxf.owner for m in target}
            if owners and page_owner not in owners:
                return True
    return False


def incident_and_restore_phase(
    work: Path,
    target_path: Path,
    archive_dir: Path,
    source_doc: ezdxf.document.Drawing,
    sel_c,
    rec: Recorder,
    fixtures: dict,
) -> None:
    print("\n=== Phase 5: resource-loss, archive restore, incremental re-delivery ===")
    archive = HandoverArchive.open(archive_dir)
    from ezdxf.assembly import HandoverManifest

    alpha_v2 = HandoverManifest.from_dict(
        json.loads(archive.manifest_path("PAGE_ALPHA", 2).read_text())
    )

    # Capture the healthy other page (PAGE_BETA) state for the no-rebuild check.
    good_doc = ezdxf.readfile(target_path)
    beta_layout = good_doc.layouts.get("PAGE_BETA")
    beta_before = [e.dxf.handle for e in beta_layout]
    beta_manifest = archive.latest_manifest("PAGE_BETA")
    beta_group_before = [
        (g.target_handle, [m.target_handle for m in g.members])
        for g in beta_manifest.groups
    ]

    # Simulate a mid-delivery failure on PAGE_ALPHA that loses a resource and
    # leaves a dangling back link in the delivered file.
    incident_path = work / "target_incident.dxf"
    incident = ezdxf.readfile(target_path)
    incident_alpha = incident.layouts.get("PAGE_ALPHA")
    incident.layers.add("LOST_RESOURCE_LAYER", color=2)
    bad_entity = incident_alpha.add_line(
        (500, 500), (501, 500), dxfattribs={"layer": "LOST_RESOURCE_LAYER"}
    )
    broken_group = incident.groups.new("INCIDENT_BROKEN_GROUP")
    broken_group.set_data([bad_entity])
    bad_entity.append_reactor_handle("FEEE")  # dangling link to a missing object
    incident.saveas(incident_path)

    incident_report = audit_handover_file(incident_path)
    rec.check(
        "incident file is rejected by reopen link audit",
        not incident_report["ok"] and bool(incident_report["dangling_reactors"]),
        f"dangling={incident_report['dangling_reactors'][:2]}",
    )

    # Restore the last error-free archived alpha version (v2 = A+B).
    restored_path = archive.restore_page("PAGE_ALPHA")
    rec.check(
        "archive restores an old alpha version snapshot",
        restored_path.exists() and restored_path.stat().st_size > 0,
        str(restored_path),
    )
    run_subprocess_audit(restored_path, archive_dir, rec, "restored-old-version")

    redeliver_path = work / "target_redeliver.dxf"
    shutil.copy2(restored_path, redeliver_path)

    redeliver_session = AssemblySession.open(redeliver_path, archive_dir)
    beta_before_reopen = [
        e.dxf.handle for e in redeliver_session.doc.layouts.get("PAGE_BETA")
    ]
    r3 = redeliver_session.assemble(
        sel_c, "PAGE_ALPHA", delivery_id="redeliver-alpha-C"
    )
    redeliver_session.save()

    m2 = alpha_v2
    m3 = archive.latest_manifest("PAGE_ALPHA")
    added_members = {m.target_handle for m in m3.members} - {
        m.target_handle for m in m2.members
    }
    added_groups = {g.target_handle for g in m3.groups} - {
        g.target_handle for g in m2.groups
    }
    c_binding = r3.group_bindings[0]
    rec.check(
        "re-delivery adds exactly the two new C members (verifiable increment)",
        len(r3.new_members) == 2
        and added_members == {m.target_handle for m in c_binding.members}
        and len(c_binding.members) == 2,
        f"added_members={sorted(added_members)} added_groups={sorted(added_groups)}",
    )
    rec.check(
        "re-delivery creates one independent C group in delivery order",
        c_binding.target_name == "SRC_GROUP_C"
        and [m.target_handle for m in c_binding.members]
        == [m.target_handle for m in r3.new_members],
        f"C group={c_binding.target_name}({c_binding.target_handle})",
    )
    unchanged_groups = all(
        any(g.target_handle == old_handle for g in m3.groups)
        and [
            m.target_handle
            for m in next(g for g in m3.groups if g.target_handle == old_handle).members
        ]
        == old_order
        for old_handle, old_order in [
            (g.target_handle, [m.target_handle for m in g.members]) for g in m2.groups
        ]
    )
    rec.check(
        "previous alpha groups A and B keep handles and order after re-delivery",
        unchanged_groups,
    )

    beta_after = [
        e.dxf.handle for e in ezdxf.readfile(redeliver_path).layouts.get("PAGE_BETA")
    ]
    rec.check(
        "healthy PAGE_BETA entities are not rebuilt (same handles and order)",
        beta_after == beta_before_reopen == beta_before,
        f"beta entity count before={len(beta_before)} after={len(beta_after)}",
    )
    beta_manifest_after = archive.latest_manifest("PAGE_BETA")
    rec.check(
        "healthy PAGE_BETA group bindings unchanged",
        [
            (g.target_handle, [m.target_handle for m in g.members])
            for g in beta_manifest_after.groups
        ]
        == beta_group_before,
    )
    run_subprocess_audit(redeliver_path, archive_dir, rec, "after-redelivery")

    rec.metrics["restored_path"] = str(restored_path)
    rec.metrics["redeliver_path"] = str(redeliver_path)


def performance_phase(work: Path, rec: Recorder) -> None:
    print("\n=== Phase 6: 100k-entity memory and repeated-assembly timing ===")
    perf_dir = work / "perf"
    perf_dir.mkdir(parents=True, exist_ok=True)
    big_path = perf_dir / "big100k.dxf"
    perf_source_path = perf_dir / "perf_source.dxf"

    if not big_path.exists():
        big = ezdxf.new("R2010")
        msp = big.modelspace()
        for i in range(100_000):
            msp.add_line((i % 1000, i // 1000), ((i % 1000) + 1, i // 1000))
        big.saveas(big_path)

    psrc = ezdxf.new("R2010")
    pm = psrc.modelspace()
    pmembers = [pm.add_line((i, 0), (i + 1, 0)) for i in range(5)]
    pg = psrc.groups.new("PERF_GROUP")
    pg.set_data(pmembers)
    psrc.saveas(perf_source_path)
    perf_source_doc = ezdxf.readfile(perf_source_path)
    perf_selection = select_source(perf_source_doc, group_names=["PERF_GROUP"])

    # Memory + three consecutive same-page assemblies in one warm session.
    mem_session = AssemblySession.open(big_path)
    tracemalloc.start()
    t0 = time.perf_counter()
    for i in range(3):
        mem_session.assemble(
            perf_selection, "Model", delivery_id=f"mem-rep-{i}", commit=False
        )
    three_assemble_seconds = time.perf_counter() - t0
    _current, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    rec.timings["three_assemble_only"] = three_assemble_seconds
    rec.metrics["new_peak_mib"] = round(peak_bytes / MI, 2)
    rec.check(
        "new traced peak for three small assemblies < 64 MiB",
        peak_bytes < LIMIT_NEW_PEAK,
        f"peak={peak_bytes / MI:.2f} MiB (limit 64 MiB)",
    )

    # Cold independent single assembly (includes one full target read).
    t0 = time.perf_counter()
    solo_session = AssemblySession.open(big_path)
    solo_session.assemble(perf_selection, "Model", delivery_id="solo", commit=False)
    single_cold_seconds = time.perf_counter() - t0
    rec.timings["single_cold_open_assemble"] = single_cold_seconds

    # Three consecutive same-page assemblies with one session open.
    t0 = time.perf_counter()
    three_session = AssemblySession.open(big_path)
    for i in range(3):
        three_session.assemble(
            perf_selection, "Model", delivery_id=f"cold-rep-{i}", commit=False
        )
    three_cold_seconds = time.perf_counter() - t0
    rec.timings["three_cold_open_plus_assemblies"] = three_cold_seconds
    ratio = three_cold_seconds / single_cold_seconds
    rec.metrics["time_ratio_three_vs_single"] = round(ratio, 3)
    rec.check(
        "three consecutive same-page assemblies <= 2x one independent assembly",
        ratio <= RATIO_LIMIT,
        f"single={single_cold_seconds:.2f}s three={three_cold_seconds:.2f}s "
        f"ratio={ratio:.2f} (limit 2.0)",
    )

    # One-shot convenience calls must reuse the cached open document and never
    # re-read the full target graph for the same path.
    cache_path = perf_dir / "big_cache.dxf"
    shutil.copy2(big_path, cache_path)
    target_reads = {"count": 0}
    original_readfile = ezdxf.readfile

    def counting_readfile(filename, *args, **kwargs):
        try:
            if Path(str(filename)).resolve() == cache_path.resolve():
                target_reads["count"] += 1
        except OSError:
            pass
        return original_readfile(filename, *args, **kwargs)

    ezdxf.readfile = counting_readfile  # type: ignore[assignment]
    try:
        for i in range(3):
            handover(
                perf_source_path,
                cache_path,
                "Model",
                group_names=["PERF_GROUP"],
                archive_dir=None,
                commit_archive=False,
                save_target=False,
                use_cache=True,
                delivery_id=f"oneshot-{i}",
            )
    finally:
        ezdxf.readfile = original_readfile  # type: ignore[assignment]
    rec.check(
        "three one-shot same-page handovers read the 100k target once",
        target_reads["count"] == 1,
        f"target full reads={target_reads['count']}",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--work",
        default=None,
        help="working directory (default: a fresh temp directory under TMPDIR)",
    )
    parser.add_argument("--keep", action="store_true", help="keep the work directory")
    args = parser.parse_args()

    if args.work:
        work = Path(args.work).resolve()
        work.mkdir(parents=True, exist_ok=True)
        keep = True
    else:
        work = Path(os.environ.get("TMPDIR", "/tmp")) / "gsb1109_62309_acceptance"
        if work.exists() and args.keep:
            shutil.rmtree(work)
        work.mkdir(parents=True, exist_ok=True)
        keep = args.keep

    rec = Recorder()
    print(f"GSB1109-PERSONAL-62309 acceptance workdir: {work}")
    try:
        functional_phase(work, rec)
    except Exception:
        import traceback

        traceback.print_exc()
        rec.check(
            "functional phase completed without exception", False, "exception raised"
        )

    report_path = work / "report.json"
    report_path.write_text(
        json.dumps(
            {
                "workdir": str(work),
                "passed": not rec.failed,
                "checks": rec.checks,
                "timings": rec.timings,
                "metrics": rec.metrics,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print("\n=== Summary ===")
    passed = sum(1 for c in rec.checks if c["passed"])
    print(f"checks: {passed}/{len(rec.checks)} passed")
    for timing, seconds in rec.timings.items():
        print(f"timing {timing}: {seconds:.3f}s")
    for key, value in rec.metrics.items():
        print(f"metric {key}: {value}")
    print(f"report: {report_path}")
    if rec.failed:
        print("FAILED CHECKS:")
        for check in rec.failed:
            print(f"  - {check['name']} -- {check['detail']}")
        return 1
    print("ALL ACCEPTANCE CHECKS PASSED")
    if not keep:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
