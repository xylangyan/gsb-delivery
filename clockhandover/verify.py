"""Independent verification of an offline handover product.

Re-parses the produced DTB from disk (never trusts the in-memory plan) and
checks every prompt-level invariant with observable pass/fail records.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pyfdt.pyfdt import FdtNode, FdtProperty, FdtPropertyBytes, FdtPropertyStrings, FdtPropertyWords

from .model import load_orders, read_json, sha256_file, write_json
from .treeaccess import AccessMeter, TreeAccess


def property_canonical(prop: FdtProperty) -> tuple[str, Any]:
    if isinstance(prop, FdtPropertyWords):
        return ("words", tuple(prop.words))
    if isinstance(prop, FdtPropertyStrings):
        return ("strings", tuple(prop.strings))
    if isinstance(prop, FdtPropertyBytes):
        return ("bytes", tuple(prop.bytes))
    return ("empty", None)


def _node_property_map(access: TreeAccess) -> dict[str, dict[str, tuple[str, Any]]]:
    result: dict[str, dict[str, tuple[str, Any]]] = {}
    for path, node in access.iter_subtree(access.root):
        result[path] = {
            prop.name: property_canonical(prop)
            for prop in node.subdata
            if isinstance(prop, FdtProperty)
        }
    return result


def _phandle_occurrences(access: TreeAccess) -> list[dict[str, Any]]:
    occurrences: list[dict[str, Any]] = []
    for path, node in access.iter_subtree(access.root):
        value = access.phandle(node)
        if value is not None:
            occurrences.append({"path": path, "phandle": value})
    return occurrences


def verify_product(package: Any, out_dir: str | Path,
                   meter: AccessMeter | None = None) -> dict[str, Any]:
    out = Path(out_dir)
    manifest = read_json(out / "manifest.json")
    checks: list[dict[str, Any]] = []

    def record(check_id: str, title: str, passed: bool, detail: str = "") -> None:
        checks.append({
            "id": check_id,
            "title": title,
            "passed": bool(passed),
            "detail": detail,
        })

    dtb_name = manifest["output_dtb"]["path"]
    dtb_path = out / dtb_name
    record(
        "artifact_files",
        "成品 DTB 与 manifest 存在且哈希一致",
        dtb_path.is_file() and (out / "manifest.json").is_file()
        and sha256_file(dtb_path) == manifest["output_dtb"]["sha256"],
        f"dtb={dtb_path} sha256={manifest['output_dtb']['sha256']}",
    )

    meter = meter or AccessMeter()
    output = TreeAccess.from_dtb(dtb_path, meter=meter, label="verify-output")
    record("dtb_parseable", "输出 DTB 可被 pyfdt 重新解析", output.root is not None)

    input_receive = TreeAccess.from_dtb(
        package.receive_path, meter=meter, label="verify-receive"
    )
    input_props = _node_property_map(input_receive)
    output_props = _node_property_map(output)

    untouched_differences: list[str] = []
    for path, props in input_props.items():
        if path not in output_props:
            untouched_differences.append(f"missing receive node {path}")
            continue
        for name, canonical in props.items():
            if output_props[path].get(name) != canonical:
                untouched_differences.append(
                    f"{path}::{name} changed: {canonical} -> "
                    f"{output_props[path].get(name)}"
                )
    record(
        "receive_base_untouched",
        "接收树原有节点与全部属性（含容量字 17）逐值保持",
        not untouched_differences,
        "; ".join(untouched_differences[:8])
        + (f" (and {len(untouched_differences) - 8} more)"
           if len(untouched_differences) > 8 else ""),
    )

    occurrences = _phandle_occurrences(output)
    seen_values: dict[int, list[str]] = {}
    for occurrence in occurrences:
        seen_values.setdefault(occurrence["phandle"], []).append(occurrence["path"])
    duplicate_phandles = {
        value: paths for value, paths in seen_values.items() if len(paths) > 1
    }
    record(
        "phandle_unique",
        "输出树内每个 phandle 值唯一（两个提供者不借同一号）",
        not duplicate_phandles,
        json.dumps(duplicate_phandles, ensure_ascii=False),
    )

    orders = load_orders(package)
    active_item_ids = {item.item_id for order in orders for item in order.items}
    rewrite_ids = [rewrite["item_id"] for rewrite in manifest["rewrites"]]
    record(
        "coverage_bijection",
        "每条活动引用恰好出现一次改写并唯一对上获准提供者",
        set(rewrite_ids) == active_item_ids and len(rewrite_ids) == len(set(rewrite_ids)),
        f"active={len(active_item_ids)} rewrites={len(rewrite_ids)}",
    )

    assignment_by_identity = {
        assignment["provider_identity"]: assignment
        for assignment in manifest["assignments"]
    }
    rewrite_failures: list[str] = []
    for rewrite in manifest["rewrites"]:
        consumer = output.resolve(rewrite["receive_consumer_path"])
        prop = output.get_property(consumer, rewrite["property"]) if consumer else None
        words = list(prop.words) if isinstance(prop, FdtPropertyWords) else None
        position = int(rewrite["cell_position"])
        if words is None or position >= len(words):
            rewrite_failures.append(f"{rewrite['item_id']}: property/cell missing")
            continue
        if words[position] != rewrite["new_phandle"]:
            rewrite_failures.append(
                f"{rewrite['item_id']}: cell {position}={words[position]} "
                f"expected {rewrite['new_phandle']}"
            )
        source_access = TreeAccess.from_dtb(
            package.source_path(rewrite["tree_id"]), meter=meter,
            label=f"verify-source-{rewrite['tree_id']}",
        )
        source_consumer = source_access.resolve(rewrite["consumer_source_path"])
        source_prop = source_access.get_property(source_consumer, rewrite["property"])
        source_words = list(source_prop.words)
        if list(rewrite["param_values_preserved"]) != source_words[
            position + 1:position + 1 + int(rewrite["provider_param_cells"])
        ]:
            rewrite_failures.append(f"{rewrite['item_id']}: parameter cells not preserved")
        provider_path = rewrite["receive_provider_path"]
        provider_node = output.resolve(provider_path)
        provider_phandle = output.phandle(provider_node) if provider_node else None
        if provider_phandle != rewrite["new_phandle"]:
            rewrite_failures.append(
                f"{rewrite['item_id']}: provider {provider_path} phandle="
                f"{provider_phandle} expected {rewrite['new_phandle']}"
            )
        resolved_provider = seen_values.get(rewrite["new_phandle"], [])
        if provider_path not in resolved_provider:
            rewrite_failures.append(
                f"{rewrite['item_id']}: rewritten phandle resolves to "
                f"{resolved_provider}, expected {provider_path}"
            )

    properties_to_check: dict[tuple[str, str, str], dict[str, Any]] = {}
    for rewrite in manifest["rewrites"]:
        key = (
            rewrite["tree_id"],
            rewrite["consumer_source_path"],
            rewrite["property"],
        )
        bucket = properties_to_check.setdefault(key, {
            "output_path": rewrite["receive_consumer_path"],
            "changes": {},
        })
        bucket["changes"][int(rewrite["cell_position"])] = int(rewrite["new_phandle"])
    for (tree_id, consumer_source_path, property_name), bucket in properties_to_check.items():
        source_access = TreeAccess.from_dtb(package.source_path(tree_id), meter=meter)
        source_consumer = source_access.resolve(consumer_source_path)
        source_prop = source_access.get_property(source_consumer, property_name)
        expected_words = list(source_prop.words)
        for position, new_value in bucket["changes"].items():
            expected_words[position] = new_value
        output_consumer = output.resolve(bucket["output_path"])
        output_prop = output.get_property(output_consumer, property_name)
        output_words = list(output_prop.words) if isinstance(output_prop, FdtPropertyWords) else None
        if output_words != expected_words:
            rewrite_failures.append(
                f"{consumer_source_path}::{property_name}: full cell array "
                f"output={output_words} expected={expected_words} "
                "(only authorized phandle cells may change)"
            )
    record(
        "rewrite_cells_exact",
        "仅授权 phandle 单元被改写，参数单元与其余字原值保留且引用可回查",
        not rewrite_failures,
        "; ".join(rewrite_failures[:8]),
    )

    sharing_failures: list[str] = []
    for assignment in manifest["assignments"]:
        item_rewrites = [
            rewrite for rewrite in manifest["rewrites"]
            if rewrite["provider_identity"] == assignment["provider_identity"]
        ]
        provider_paths = {rewrite["receive_provider_path"] for rewrite in item_rewrites}
        if len(provider_paths) != 1:
            sharing_failures.append(
                f"{assignment['provider_identity']}: multiple receive providers {provider_paths}"
            )
        if assignment["assigned_phandle"] is not None:
            paths = seen_values.get(int(assignment["assigned_phandle"]), [])
            if assignment["receive_provider_path"] not in paths:
                sharing_failures.append(
                    f"{assignment['provider_identity']}: assigned phandle "
                    f"{assignment['assigned_phandle']} not on "
                    f"{assignment['receive_provider_path']} (found {paths})"
                )
        for entry in manifest["path_map"]:
            if entry["kind"] == "provider" and entry["provider_identity"] == assignment["provider_identity"]:
                source_node = TreeAccess.from_dtb(
                    package.source_path(assignment["tree_id"]), meter=meter
                ).resolve(entry["source_path"])
                target_node = output.resolve(entry["receive_path"])
                if source_node is None or target_node is None:
                    sharing_failures.append(
                        f"{assignment['provider_identity']}: path map node missing"
                    )
                    continue
                source_props = _node_property_map(
                    TreeAccess.from_dtb(package.source_path(assignment["tree_id"]), meter=meter)
                ).get(entry["source_path"], {})
                target_props = output_props.get(entry["receive_path"], {})
                for name, canonical in source_props.items():
                    if name == "phandle":
                        if target_props.get(name) != ("words", (int(assignment["assigned_phandle"]),)):
                            sharing_failures.append(
                                f"{entry['receive_path']}::phandle not assigned value"
                            )
                        continue
                    if target_props.get(name) != canonical:
                        sharing_failures.append(
                            f"{entry['receive_path']}::{name} drifted from source"
                        )
    record(
        "provider_identity_and_sharing",
        "同源真实时钟的多条引用共享同一接收提供者；提供者其余属性随源保值",
        not sharing_failures,
        "; ".join(sharing_failures[:8]),
    )

    trace_failures: list[str] = []
    for entry in manifest["traceability"]["source_to_receive"]:
        if output.resolve(entry["receive_path"]) is None:
            trace_failures.append(f"receive path missing: {entry['receive_path']}")
        source_access = TreeAccess.from_dtb(
            package.source_path(entry["tree_id"]), meter=meter
        )
        if source_access.resolve(entry["source_path"]) is None:
            trace_failures.append(f"source path missing: {entry['source_path']}")
    record(
        "bidirectional_traceability",
        "源路径与接收路径在成品 manifest 中双向可回查",
        not trace_failures,
        "; ".join(trace_failures[:8]),
    )

    capacity_checks: list[str] = []
    for path, props in input_props.items():
        if "capacity" in props:
            expected = props["capacity"]
            actual = output_props.get(path, {}).get("capacity")
            if actual != expected:
                capacity_checks.append(f"{path} capacity {expected} -> {actual}")
    record(
        "ordinary_capacity_words",
        "普通容量字（含恰好等于 17 者）保持原值且未被当作 phandle 改写",
        not capacity_checks,
        "; ".join(capacity_checks) or "all capacity properties preserved",
    )

    ok = all(check["passed"] for check in checks)
    report = {
        "schema": "gsb1109-product-verification/v1",
        "ok": ok,
        "out_dir": str(out),
        "checks": checks,
        "access": meter.summary(),
    }
    write_json(out / "verification.json", report)
    return report


def render_verification_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# 成品独立核验报告",
        "",
        f"结论：**{'全部通过' if report['ok'] else '存在失败项'}**",
        "",
        "| 检查 | 结果 | 证据 |",
        "| --- | --- | --- |",
    ]
    for check in report["checks"]:
        detail = check["detail"].replace("|", "\\|").replace("\n", " ")
        if len(detail) > 240:
            detail = detail[:237] + "..."
        lines.append(
            f"| {check['title']} (`{check['id']}`) | "
            f"{'PASS' if check['passed'] else 'FAIL'} | {detail} |"
        )
    lines.append("")
    return "\n".join(lines) + "\n"


def write_verification_markdown(report: dict[str, Any], out_dir: str | Path) -> Path:
    path = Path(out_dir) / "VERIFICATION.md"
    path.write_text(render_verification_markdown(report), encoding="utf-8")
    return path
