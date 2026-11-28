# Planning demo

Offline reconciliation of the collection sheet against `pygbif.planning`.
No credentials or network access are needed.

```bash
python -m pygbif.planning.cli scenarios demos/planning/two_slot_sheet.json
python -m pygbif.planning.cli plan demos/planning/two_slot_sheet.json
python -m pygbif.planning.cli plan demos/planning/monthly_sheet.json
python tmp/reconcile.py
```

The two-slot sheet uses `A={1,2,4}`, `B={1,3,4}`, `H={1,4}` before the
review and `N={2,6,7}` / `S={3,8,9}` after it.  With no reply, the first
request is `H` (2 rows).  The two continuations are:

| Reply | Requests | Billed rows |
| --- | --- | --- |
| north | `H` day 1, `N` day 2 | 2 + 3 = 5 |
| south | `H` day 1, `S` day 2 | 2 + 3 = 5 |

With a known northern control reply the first request is `A` (3 rows); with a
known southern reply it is `B` (3 rows).

`demos/planning/monthly_sheet.json` has 24 stations.  Its full reply product
is `2**22` scenarios, but announcements join stations 1-2 and 9-10, so the
largest connected component has 2 scenarios.  The plan needs 48 requests and
96 billed rows and does not enumerate the global product.
