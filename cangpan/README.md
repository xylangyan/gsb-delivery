# Cangpan (仓盘) — provenance-aware inventory registry

Cangpan reads inventory details with pydash-compatible path semantics and keeps
accurate provenance across two key styles, stable-identity public references,
dual-signature cross-table moves, versioned catalogs and reopenable reports.

## Path contract

The same object can contain both a literal dotted key and a nested route:

```python
from cangpan import read

doc = {"a.b": 5, "a": {"b": 3}}
read(doc, "a.b")      # 3 — dotted string is split into nested segments
read(doc, ["a.b"])   # 5 — a list path is explicit literal segments
read(doc, ["a", "b"])  # 3 — explicit nested segments
```

Source identity is `(style, segments)`, so `"a.b"` (dotted → `("a", "b")`) and
`["a.b"]` (list → `("a.b",)`) are never merged into one source, even though
their display text is identical.

## End-to-end scenario

```python
from cangpan import CangpanSystem

system = CangpanSystem(tables={
    "source": {"list": [{"id": "A", "name": "同名物件"}]},
    "target": {"page": {"items": {}}},
})

# Stable identity A is bound to two public references on two pages.
system.adopt_object("A", "source", ["list", 0], name="同名物件")
system.publish_reference("page-one", "A", reference_id="REF-1")
system.publish_reference("page-two", "A", reference_id="REF-2")

# Cross-table move on one batch needs both actual tables to sign.
system.request_move(
    "A", "source", "target", "BATCH-1",
    source_path=["list", 0], target_path=["page", "items", "A"],
)
system.sign_move("BATCH-1", role="source")
system.move_status("BATCH-1")   # "in_transit"; public/official version stays old
system.sign_move("BATCH-1", role="target")
system.move_status("BATCH-1")   # "formal"; one atomic catalog commit

# The identity-bound references still resolve to A at its new position.
system.resolve_reference("REF-1").object.object_id  # "A"

# B, a same-named object, occupies A's old slot; positional reads follow it.
system.register_object("B", name="同名物件", table="source", path=["list", 0])
system.read(["list", 0], table="source")["id"]     # "B"

# Reports capture the catalog version and reopen against that historical dir.
report = system.create_report("old report",
                              queries=[("source", ["list", 0])])
reopened = system.reopen_report(report.report_id)
reopened.read("source", ["list", 0])["id"]         # "B" as of report version

# References die only on revocation or approved deletion of the identity.
system.revoke_reference("REF-2")
system.approve_delete("A")
system.reference_is_valid("REF-1")                  # False (object_deleted)
```

Move statuses are exactly `returned` (退回), `in_transit` (在途) and
`formal` (正式). A rejected/returned signature leaves the catalog and all
public/official views on the old version.

## Scale

The original (potentially hundreds-of-thousands-of-paths) table documents are
kept as a shared base. Commits store only sparse overlay deltas for changed
slots; reads walk `O(depth)` segments and extra peak memory is proportional to
the affected region and the actual references, not the whole catalog.

## Import surfaces

The canonical package is `cangpan`; root-level compatibility modules
(`warehouse`, `inventory`, `ledger`, `signbook`, `sign_register`,
`provenance`, `catalog`, `reports`, `references`, `moves`, `paths`,
`gsb1109`, `solution`, `task`) re-export the same API. Common facade aliases
include `Warehouse`, `Inventory`, `Cangpan`, `WarehouseSystem`,
`InventorySystem`; registry aliases include `SignLedger`/`SourceLedger`,
`MoveCoordinator`/`MoveRegistry`, `ReportBook`, `ReferenceRegistry`,
`Catalog`/`VersionedCatalog`.
