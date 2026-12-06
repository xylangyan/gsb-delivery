# Named-graph RDF list catalog

This directory is the handover catalog for three named graphs, each holding a
two-cell RDF list.  The three roots are distinct.  In the original data the
second cell is the same blank node `_:t` in all three graphs, and its value is
`原件` in all three.

## Files

- `data/stage-1-original.nq` — the original catalog, with three named graphs
  and the shared `_:t` tail.  This file is reopenable and each graph reads
  correctly on its own.
- `data/stage-2a-east-middle.nq` — after the `east+middle` change order.
  East keeps the signed `_:t`; middle receives one fresh tail `_:middle-t`.
  `east+middle` and `middle+west` both read correctly.  No further node is
  added for `middle+west`.
- `data/stage-2b-middle-west.nq` — identical to stage 2a.  The `middle+west`
  view needs no additional change once middle has its own tail.
- `data/stage-2c-east-west.nq` — adds one more node, `_:west-t`, for the
  required `east+west` view.  Total actual nodes added across the staged
  handover: **2** (one middle copy required by `east+middle`, plus one west
  copy required by `east+west`).
- `provenance/change-orders.nt` — the complete change orders in RDF.  Each
  order names its graph, original source node, replacement node, every deleted
  statement, every inserted statement, every rewired incoming `rdf:rest`
  reference, and the one view it unlocks.
- `provenance/provenance.json` — per-root original and final numbering,
  element order, cells, and replacements for every stage.
- `provenance/signed-west-refusal.json` — the signed-west variant: the two
  delivered views are accepted, and `east+west` is explicitly refused with
  the blocked node and both signed positions.
- `tools/generate.rb` — regenerates all artifacts from the library reconciler.
- `tools/apply_change_orders.rb` — independently replays the RDF change
  orders against a starting N-Quads file.
- `tools/verify.rb` — acceptance-style checks over every stage and every
  required receiving view.

## Required views and results

For each stage, every root is read with the existing `RDF::List` code and
`valid?`; the element sequence must remain `["east-1", "原件"]`,
`["middle-1", "原件"]`, `["west-1", "原件"]`.

| View | stage 1 | stage 2a / 2b | stage 2c |
| --- | --- | --- | --- |
| east alone | valid | valid | valid |
| middle alone | valid | valid | valid |
| west alone | valid | valid | valid |
| east+middle | **invalid** | valid | valid |
| middle+west | **invalid** | valid | valid |
| east+west | **invalid** | **invalid** | valid |

Stage 2c is the catalog to deliver for all three required merges.  The
incremental requirement is visible in the change orders: one new actual node
when `east+middle` is opened, no new node for `middle+west`, and one further
node only when `east+west` is opened.  A fresh `east+west` view considered on
its own needs one west copy; the second actual node in the staged handover is
middle's copy, which the earlier `east+middle` view already required.

## Signed west

West's tail `_:t` is **not** pinned in the delivered scenario, which is why
`east+west` can be satisfied by moving west to `_:west-t`.  If west's tail is
signed to `_:t` as well, the `east+west` view is blocked: both east and west
must retain `_:t`, and a shared non-head cell cannot have exactly one
incoming reference.  The reconciler refuses that view with a
`RDF::List::Reconciler::Conflict` naming the signed occurrences, and adds no
node for it.  The `east+middle` and `middle+west` views remain deliverable.

## Why the staged handover adds two copies

The cumulative minimum for the declared views is two actual nodes: middle's
copy is required as soon as `east+middle` is opened, and west's copy is
required once `east+west` is added.  A fresh `east+west`-only view needs one
copy (west), not two.  Moving only west to a fresh tail is sufficient only
when middle is not also sharing `_:t` in an earlier view; after the
`east+middle` change order, middle already has its own cell.  The reconciler
computes each minimum by actually merging and calling the existing
`RDF::List#valid?`, not by comparing `rdf:first` values.

## Root numbering and element order

No root is ever renumbered.  `_:east-root`, `_:middle-root`, and
`_:west-root` remain the roots in every stage, and the provenance records the
original and final root for each graph.  Only non-root cells may receive a
fresh occurrence.  The change orders also record the preceding cell's
`rdf:rest` statement whenever a replacement occurs later in a chain; no tail
value is changed without rewiring that reference.

## Verification

```
bundle exec ruby deliveries/listed-catalog/tools/generate.rb
bundle exec ruby deliveries/listed-catalog/tools/verify.rb
bundle exec rspec spec/model_list_reconciler_spec.rb
```

The last command covers the library-level cases: incremental copy counts,
long-list tail collisions, differing `rdf:rest` successors, distinct nodes
with equal `rdf:first`, root-sharing refusal, and the signed-west conflict.
