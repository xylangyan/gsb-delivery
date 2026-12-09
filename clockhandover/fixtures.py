"""Deterministic scenario fixtures for the phandle clock-handover task.

The generated world matches the ticket story:

* ``source-a.dtb`` / ``source-b.dtb`` are independent DTBs, each with its own
  real clock provider carrying source phandle 17 at a different node path.
* Source A has two devices sharing ``clock-a`` plus a multi-entry ``clocks``
  property; an ordinary ``capacity = <17>`` word is present as a decoy.
* The receive DTB uses phandles 15/16 but never 17, and contains the same
  ordinary capacity word 17.
* ``receive-collision.dtb`` additionally has an *unlocked* legacy node with
  phandle 17.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pyfdt.pyfdt import Fdt, FdtNode, FdtPropertyStrings, FdtPropertyWords

from .model import (
    SCHEMA_PACKAGE,
    ApprovalTicket,
    now_iso,
    write_json,
)
from .orders import build_work_order


def words(name: str, values: list[int]) -> FdtPropertyWords:
    return FdtPropertyWords(name, values)


def strings(name: str, values: list[str]) -> FdtPropertyStrings:
    return FdtPropertyStrings(name, values)


def node(name: str, properties: list[Any] | None = None,
         children: list[FdtNode] | None = None) -> FdtNode:
    result = FdtNode(name)
    for prop in properties or []:
        result.append(prop)
    for child in children or []:
        child.set_parent_node(result)
        result.append(child)
    return result


def fdt_with_root(root: FdtNode) -> Fdt:
    fdt = Fdt(version=17, last_comp_version=16)
    fdt.add_rootnode(root)
    return fdt


def write_dtb(fdt: Fdt, path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(fdt.to_dtb())
    return path


def make_source_a_fdt(unrelated_nodes: int = 12) -> Fdt:
    clock_a = node("clock-a@3000", [
        strings("compatible", ["gsb,clock-a"]),
        words("reg", [0x3000, 0x1000]),
        words("#clock-cells", [1]),
        words("phandle", [17]),
        strings("clock-output-names", ["clk_a"]),
    ])
    dev_a1 = node("dev-a1@1000", [
        strings("compatible", ["gsb,dev-a1"]),
        words("reg", [0x1000, 0x100]),
        words("clocks", [17, 3]),
        strings("clock-names", ["clk"]),
    ])
    dev_a2 = node("dev-a2@1100", [
        strings("compatible", ["gsb,dev-a2"]),
        words("reg", [0x1100, 0x100]),
        words("clocks", [17, 4]),
        strings("clock-names", ["clk"]),
    ])
    dev_a3 = node("dev-a3@1200", [
        strings("compatible", ["gsb,dev-a3"]),
        words("reg", [0x1200, 0x100]),
        words("clocks", [17, 5, 17, 6]),
        strings("clock-names", ["clk0", "clk1"]),
    ])
    power_cap = node("power-cap@4000", [
        strings("compatible", ["gsb,power-cap"]),
        words("capacity", [17]),
        words("rated-capacity", [200]),
    ])
    soc = node("soc", [
        strings("compatible", ["simple-bus"]),
        words("#address-cells", [1]),
        words("#size-cells", [1]),
    ], [clock_a, dev_a1, dev_a2, dev_a3, power_cap])

    growth_children = [
        node(f"grow-{index:04d}@{0x8000 + index:x}", [
            words("reg", [0x8000 + index, 0x10]),
            words("vendor-data", [index, index * 2]),
        ])
        for index in range(unrelated_nodes)
    ]
    unrelated = node("unrelated", [
        strings("compatible", ["gsb,unrelated-branch"]),
    ], growth_children)

    root = node("/", [
        words("#address-cells", [1]),
        words("#size-cells", [1]),
        strings("model", ["gsb1109-source-a"]),
        strings("compatible", ["gsb,source-a-root"]),
    ], [soc, unrelated])
    return fdt_with_root(root)


def make_source_b_fdt() -> Fdt:
    clock_b = node("clock-b@2000", [
        strings("compatible", ["gsb,clock-b"]),
        words("reg", [0x2000, 0x800]),
        words("#clock-cells", [2]),
        words("phandle", [17]),
        strings("clock-output-names", ["clk_b"]),
    ])
    dev_b = node("dev-b@200", [
        strings("compatible", ["gsb,dev-b"]),
        words("reg", [0x200, 0x100]),
        words("clocks", [17, 1, 2]),
        strings("clock-names", ["bclk"]),
    ])
    cap_b = node("cap-b@5000", [
        strings("compatible", ["gsb,cap-b"]),
        words("capacity", [17]),
    ])
    other = node("other", [
        strings("compatible", ["simple-bus"]),
        words("#address-cells", [1]),
        words("#size-cells", [1]),
    ], [clock_b, dev_b, cap_b])
    root = node("/", [
        words("#address-cells", [1]),
        words("#size-cells", [1]),
        strings("model", ["gsb1109-source-b"]),
        strings("compatible", ["gsb,source-b-root"]),
    ], [other])
    return fdt_with_root(root)


def make_receive_fdt(collision: bool = False) -> Fdt:
    clock_existing = node("clock-existing@900", [
        strings("compatible", ["gsb,clock-existing"]),
        words("reg", [0x900, 0x100]),
        words("#clock-cells", [1]),
        words("phandle", [16]),
    ])
    uart = node("uart@100", [
        strings("compatible", ["gsb,uart"]),
        words("reg", [0x100, 0x100]),
        words("clocks", [16, 0]),
        strings("clock-names", ["uartclk"]),
    ])
    soc = node("soc", [
        strings("compatible", ["simple-bus"]),
        words("#address-cells", [1]),
        words("#size-cells", [1]),
    ], [clock_existing, uart])

    capacity_box = node("capacity-box@700", [
        strings("compatible", ["gsb,capacity-box"]),
        words("capacity", [17]),
        words("capacity-total", [256]),
    ])
    monitor = node("monitor", [], [capacity_box])

    locked_clock = node("locked-clock@800", [
        strings("compatible", ["gsb,locked-clock"]),
        words("reg", [0x800, 0x100]),
        words("#clock-cells", [1]),
        words("phandle", [15]),
    ])
    secure = node("secure", [], [locked_clock])

    root_children = [soc, monitor, secure]
    if collision:
        legacy_clock = node("clock-old@600", [
            strings("compatible", ["gsb,legacy-clock"]),
            words("reg", [0x600, 0x100]),
            words("#clock-cells", [1]),
            words("phandle", [17]),
            strings("status", ["okay"]),
        ])
        legacy = node("legacy", [], [legacy_clock])
        root_children.append(legacy)

    root = node("/", [
        words("#address-cells", [1]),
        words("#size-cells", [1]),
        strings("model", ["gsb1109-receive"]),
        strings("compatible", ["gsb,receive-root"]),
    ], root_children)
    return fdt_with_root(root)


RECEIVE_LOCKS = {
    "schema": "gsb1109-receive-locks/v1",
    "locked_node_paths": ["/secure/locked-clock@800"],
    "locked_phandles": [15],
    "note": "锁定的接收节点不参与任何批准编号分配；未列入的同号节点视为未锁。",
}


def _write_ticket(path: Path, ticket: ApprovalTicket) -> Path:
    return write_json(path, ticket.to_dict())


def build_solo_a_package(pkg_dir: str | Path,
                         unrelated_nodes: int = 12,
                         collision_receive: bool = False) -> dict[str, Any]:
    pkg = Path(pkg_dir)
    (pkg / "sources").mkdir(parents=True, exist_ok=True)
    (pkg / "work-orders").mkdir(parents=True, exist_ok=True)
    (pkg / "tickets").mkdir(parents=True, exist_ok=True)

    source_dtb = pkg / "sources" / "source-a.dtb"
    write_dtb(make_source_a_fdt(unrelated_nodes=unrelated_nodes), source_dtb)
    write_dtb(make_receive_fdt(collision=collision_receive), pkg / "receive.dtb")
    write_json(pkg / "locks.json", RECEIVE_LOCKS)

    order = build_work_order(
        source_dtb,
        work_order_id="WO-A",
        tree_id="DTB-A",
        branch_root="/soc",
        source_dtb_label="sources/source-a.dtb",
        out_path=pkg / "work-orders" / "WO-A.json",
    )
    ticket = ApprovalTicket(
        ticket_id="TICKET-A",
        work_order_id="WO-A",
        tree_id="DTB-A",
        provider_source_path="/soc/clock-a@3000",
        preserve_phandle=17,
        allowed_phandles=[17],
        authorized_item_ids=[item.item_id for item in order.items],
        status="approved",
        signer="clock-approval-board",
        signed_at=now_iso(),
        note="设备分支A保号批准：接收树必须为真实时钟 /soc/clock-a@3000 保留 phandle 17",
    )
    _write_ticket(pkg / "tickets" / "TICKET-A.json", ticket)
    package_manifest = {
        "schema": SCHEMA_PACKAGE,
        "case_id": pkg.name,
        "receive": "receive.dtb",
        "receive_locks": "locks.json",
        "sources": {
            "DTB-A": {"dtb": "sources/source-a.dtb", "label": "设备分支A来源DTB"},
        },
        "branches": [
            {
                "branch_id": "BR-A",
                "tree_id": "DTB-A",
                "order": "work-orders/WO-A.json",
                "mount": "/imported/DTB-A",
            }
        ],
        "tickets": ["tickets/TICKET-A.json"],
        "countersigns": [],
    }
    write_json(pkg / "package.json", package_manifest)
    return {
        "package_dir": pkg,
        "order": order,
        "ticket": ticket,
        "source_dtb": source_dtb,
    }


def build_solo_b_package(pkg_dir: str | Path) -> dict[str, Any]:
    pkg = Path(pkg_dir)
    (pkg / "sources").mkdir(parents=True, exist_ok=True)
    (pkg / "work-orders").mkdir(parents=True, exist_ok=True)
    (pkg / "tickets").mkdir(parents=True, exist_ok=True)

    source_dtb = pkg / "sources" / "source-b.dtb"
    write_dtb(make_source_b_fdt(), source_dtb)
    write_dtb(make_receive_fdt(collision=False), pkg / "receive.dtb")
    write_json(pkg / "locks.json", RECEIVE_LOCKS)

    order = build_work_order(
        source_dtb,
        work_order_id="WO-B",
        tree_id="DTB-B",
        branch_root="/other",
        source_dtb_label="sources/source-b.dtb",
        out_path=pkg / "work-orders" / "WO-B.json",
    )
    ticket = ApprovalTicket(
        ticket_id="TICKET-B",
        work_order_id="WO-B",
        tree_id="DTB-B",
        provider_source_path="/other/clock-b@2000",
        preserve_phandle=17,
        allowed_phandles=[17],
        authorized_item_ids=[item.item_id for item in order.items],
        status="approved",
        signer="clock-approval-board",
        signed_at=now_iso(),
        note="设备分支B保号批准：接收树必须为真实时钟 /other/clock-b@2000 保留 phandle 17",
    )
    _write_ticket(pkg / "tickets" / "TICKET-B.json", ticket)
    package_manifest = {
        "schema": SCHEMA_PACKAGE,
        "case_id": pkg.name,
        "receive": "receive.dtb",
        "receive_locks": "locks.json",
        "sources": {
            "DTB-B": {"dtb": "sources/source-b.dtb", "label": "设备分支B来源DTB"},
        },
        "branches": [
            {
                "branch_id": "BR-B",
                "tree_id": "DTB-B",
                "order": "work-orders/WO-B.json",
                "mount": "/imported/DTB-B",
            }
        ],
        "tickets": ["tickets/TICKET-B.json"],
        "countersigns": [],
    }
    write_json(pkg / "package.json", package_manifest)
    return {
        "package_dir": pkg,
        "order": order,
        "ticket": ticket,
        "source_dtb": source_dtb,
    }


@dataclass
class ScenarioPaths:
    root: Path
    package_main: Path
    package_solo_a: Path
    package_solo_b: Path
    package_collision: Path


def build_scenario(root: str | Path, unrelated_nodes: int = 12) -> ScenarioPaths:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)

    main = root / "package-main"
    (main / "sources").mkdir(parents=True, exist_ok=True)
    (main / "work-orders").mkdir(parents=True, exist_ok=True)
    (main / "tickets").mkdir(parents=True, exist_ok=True)

    source_a = main / "sources" / "source-a.dtb"
    source_b = main / "sources" / "source-b.dtb"
    write_dtb(make_source_a_fdt(unrelated_nodes=unrelated_nodes), source_a)
    write_dtb(make_source_b_fdt(), source_b)
    write_dtb(make_receive_fdt(collision=False), main / "receive.dtb")
    write_json(main / "locks.json", RECEIVE_LOCKS)

    order_a = build_work_order(
        source_a, "WO-A", "DTB-A", "/soc",
        source_dtb_label="sources/source-a.dtb",
        out_path=main / "work-orders" / "WO-A.json",
    )
    order_b = build_work_order(
        source_b, "WO-B", "DTB-B", "/other",
        source_dtb_label="sources/source-b.dtb",
        out_path=main / "work-orders" / "WO-B.json",
    )
    ticket_a = ApprovalTicket(
        ticket_id="TICKET-A", work_order_id="WO-A", tree_id="DTB-A",
        provider_source_path="/soc/clock-a@3000", preserve_phandle=17,
        allowed_phandles=[17],
        authorized_item_ids=[item.item_id for item in order_a.items],
        signed_at=now_iso(),
        note="设备分支A独立保号批准票",
    )
    ticket_b = ApprovalTicket(
        ticket_id="TICKET-B", work_order_id="WO-B", tree_id="DTB-B",
        provider_source_path="/other/clock-b@2000", preserve_phandle=17,
        allowed_phandles=[17],
        authorized_item_ids=[item.item_id for item in order_b.items],
        signed_at=now_iso(),
        note="设备分支B独立保号批准票（真实源节点与A不同）",
    )
    write_json(main / "tickets" / "TICKET-A.json", ticket_a.to_dict())
    write_json(main / "tickets" / "TICKET-B.json", ticket_b.to_dict())
    write_json(main / "package.json", {
        "schema": SCHEMA_PACKAGE,
        "case_id": "GSB1109-PERSONAL-62384-main",
        "receive": "receive.dtb",
        "receive_locks": "locks.json",
        "sources": {
            "DTB-A": {"dtb": "sources/source-a.dtb", "label": "设备分支A来源DTB"},
            "DTB-B": {"dtb": "sources/source-b.dtb", "label": "设备分支B来源DTB"},
        },
        "branches": [
            {"branch_id": "BR-A", "tree_id": "DTB-A",
             "order": "work-orders/WO-A.json", "mount": "/imported/DTB-A"},
            {"branch_id": "BR-B", "tree_id": "DTB-B",
             "order": "work-orders/WO-B.json", "mount": "/imported/DTB-B"},
        ],
        "tickets": ["tickets/TICKET-A.json", "tickets/TICKET-B.json"],
        "countersigns": [],
    })

    solo_a = root / "package-solo-a"
    solo_b = root / "package-solo-b"
    collision = root / "package-collision"
    build_solo_a_package(solo_a, unrelated_nodes=unrelated_nodes)
    build_solo_b_package(solo_b)
    build_solo_a_package(collision, unrelated_nodes=unrelated_nodes,
                         collision_receive=True)
    return ScenarioPaths(
        root=root,
        package_main=main,
        package_solo_a=solo_a,
        package_solo_b=solo_b,
        package_collision=collision,
    )
