---
title: Binary Tree Volumes
---

# 📦 Volumes

Plan sparse deliveries from a binary tree without copying empty slots into the
record. Each volume is rooted at an approved original node, numbers its root as
slot 1, its left child as `2 * parent`, and its right child as `2 * parent + 1`.
Only requested parts and the connectors on their original paths are recorded.

## Planning

```python
from bigtree import BinaryNode, plan_volumes

r = BinaryNode("R")
x = BinaryNode("X")
l = BinaryNode("L")
y = BinaryNode("Y")
z = BinaryNode("Z")
r.right = x
x.left = l
x.right = y
y.right = z

plan = plan_volumes(
    r,
    {"L": ["R", "X"], "Z": ["R", "X", "Y"]},
    max_slot=7,
    max_rows=4,
)
```

The plan opens one volume at `X` with four records:

| Slot | Original id | Kind      |
|------|-------------|-----------|
| 1    | X           | connector |
| 2    | L           | requested |
| 3    | Y           | connector |
| 7    | Z           | requested |

`plan.volumes[0].slot_map` gives this mapping directly. Slots 4, 5 and 6 stay
empty; they are never filled by shifting `Y` or `Z` left.

## Receipts and diagnostics

Each requested part receives exactly one receipt with its volume, slot and full
original left/right path:

```python
receipt = plan.receipt_for("Z")
assert (receipt.slot, receipt.path, receipt.original_path) == (7, "RR", "RRR")
```

If an approved root cannot serve a part, the plan reports the part's real slot
and connector count instead of silently matching another part by display name:

```python
plan = plan_volumes(r, {"L": ["R"], "Z": ["R"]}, max_slot=7, max_rows=5)
assert not plan.deliverable
requirement = plan.undeliverable_requests[0].requirements[0]
assert (requirement.slot, requirement.connector_rows) == (15, 3)
```

Pass `strict=True` to raise `UndeliverableRequestError` with the same details.

## Reopening and rebuilding

`DeliveryPlan` round-trips through JSON, retaining the real left/right structure:

```python
plan.write("plan.json")
reopened = DeliveryPlan.from_json(open("plan.json", encoding="utf-8").read())
tree = reopened.rebuild()
assert tree.right.left is None
assert tree.right.right.node_name == "Z"
```

-----

::: bigtree.binarytree.volumes
