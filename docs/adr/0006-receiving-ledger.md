# Local receiving ledger

`pypyr.steps.receiving*` record and consolidate intake receipts inside a local
ledger. Identity is always `(work_order, step)`; display material is stored
for reference and never used for lookup. Attempt state and settled state are
kept apart: a step is `done` only when a formal `completion` receipt exists
for its stable identity.

See `pypyr/receiving/README.md` for the model and the gate rules.
