---
title: Stocktake
---

# 📦 Stocktake

Reconcile a warehouse parent-child registration from a pandas DataFrame.

A registration can mix new orders and old orders:

- A new order fills its **explicit parent internal id**.
- An old order carries the **candidate parent internal ids** approved when the order was received.
- Rows without stock register racks, bins, and warehouses.

Every node has at most one parent, must connect back to the total warehouse,
must not collide with a sibling name, and must not form a cycle.

A stock row is booked into a warehouse only when **every** legal global
attachment gives it the same full path. Otherwise it stays pending, even when
every legal attachment would end in the same warehouse.

## Import

```python
import pandas as pd
from bigtree import dataframe_to_stocktake

data = pd.DataFrame([
    ["总仓", "总仓", 0, None, []],
    ["北仓", "北仓", 0, "总仓", []],
    ["南仓", "南仓", 0, "总仓", []],
    ["R1", "R1", 0, "北仓", []],
    ["R2", "R2", 0, "南仓", []],
    ["R3", "R3", 0, "南仓", []],
    ["C", "备件箱", 0, "R1", []],
    ["A1", "备件箱", 1, None, ["R1", "R2"]],
    ["D1", "盘点车-1", 7, None, ["A1", "R2"]],
], columns=["id", "name", "quantity", "parent", "candidates"])

stocktake = dataframe_to_stocktake(data)
stocktake.subtotal("北仓")   # 0
stocktake.pending()          # 8
```

Column names are inferred when omitted, accepting common English and Chinese
aliases. Candidates may also be a comma- or whitespace-separated string.

## Export

`stocktake.to_dataframe()` returns one row per internal id with the original
order id, approved candidates, confirmed direct parent, determined full path,
and warehouse. Pending rows have no confirmed parent or path.

## Corrections

```python
stocktake.rename("C", "空位")            # reviewer corrects a node name
stocktake.lock_parent("A20", "R20")     # reviewer locks an old order to a parent
stocktake.unlock_parent("A20")          # reviewer releases the lock
```

A correction that leaves the whole registration without a legal attachment is
rejected: subtotals and pending quantities stay at their pre-correction values,
and `result.conflicts` lists the original orders and the correction that block it.

Each call returns a `Result`. `result.changes` contains the stock rows newly
determined, moved to pending, or re-pathed by that call, so a team can update
the lists it has already issued.

-----

::: bigtree.stocktake.core
