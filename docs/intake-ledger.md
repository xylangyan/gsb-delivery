# Source-scoped intake ledger

A long-running intake process (for example a resident pypyr runner that
receives mail) registers attachment paths into a pending-intake list from
nested child pipelines. On failure it must take back **only the paths that
run registered**, even when another parallel check wrote to the same key in
the meantime. The built-in `pypyr.steps.contextmerge`, `pypyr.steps.append`
and `pypyr.steps.set` mutate context without remembering who changed what, so
they cannot do this safely.

The intake ledger adds source-scoped, auditable, revocable context writes on
top of the existing context. The built-in steps are intentionally left
untouched: ordinary `contextmerge` keeps its original, untracked semantics.

## Steps

All steps live under `pypyr.steps.*` and store their bookkeeping in one
context key, `_intakeLedger`.

| Step | Purpose |
| --- | --- |
| `intakeappend` | Append/extend a context list, scoped to a source id. |
| `intakeset` | Bind a context key, remembering the previous binding. |
| `intakemerge` | Merge a Mapping (nested Mappings, lists, plain keys). |
| `intakerevoke` | Replay the inverse of one source's still-valid writes. |
| `intakeaudit` | Copy a read-only ledger view into context. |

Every write records the **actually formatted** key (not the formatting
expression), the calling pipeline, the source id, the operation and the
before/after state. Keys may contain the usual `{...}` formatting
expressions, e.g. `key: '{bucket}'`.

## Worked example: aliases and a parallel write

`review` and `archive` start as two aliases of one live path table.

1. A child step appends `f` using `{bucket}` while `bucket == review`.
2. A qualified parallel check appends `f2` to `archive` (the same list).
3. The same check moves `bucket` to `next`.
4. The first run's follow-up validation fails.

A naive "inverse of the current context" would touch `next`; deleting the
whole `archive` entry would lose `f2`. The ledger instead removes exactly
the slice the failed run registered, so both aliases still point at the same
live list and it contains only `f2`.

```yaml
- name: pypyr.steps.intakeappend
  in:
    intakeAppend:
      source: '{sourceId}'
      key: '{bucket}'
      addMe: f
- name: pypyr.steps.intakerevoke
  in:
    intakeRevoke:
      source: '{sourceId}'
      raiseOnConflict: false
```

## Worked example: replacing a whole list

A step may really replace `review` with a new list, breaking the alias.

- Revoking it restores `review` to its own previous binding only.
- Content later committed to `archive` is never migrated onto the replaced
  list.
- The previous binding stays inspectable in the prior run's ledger entry
  (`beforeType` / `beforeRepr`).

## Revocation and conflicts

`intakerevoke` replays entries newest first.

- An **append** is undone by removing exactly that run's slice, and only if
  the list object and the preceding snapshot are unchanged.
- A **binding** is undone only while the installed object is still the one
  recorded in the entry; otherwise the later write wins.

Where a later, independent run replaced the same location, the ledger does
not clobber it. The entry is marked `conflict`, the business context is left
untouched and the conflict is reported:

- by default `intakerevoke` raises `pypyr.errors.IntakeConflictError` (the
  report is written to context first, so an `on_failure` group can read it);
- with `raiseOnConflict: false` it returns the report in
  `intakeRevokeResult` and keeps going.

Entries are never hard-deleted: `active`, `revoked` and `conflict` states all
stay in the ledger, so the full take/revoke history remains auditable.

## Audit by source id

```yaml
- name: pypyr.steps.intakeaudit
  in:
    intakeAudit:
      source: MAIL-2026-001
```

This writes a deep-copied entry list to `intakeAuditResult` and the distinct
source ids to `intakeAuditSources`. Each entry can be filtered by source,
formatted key and pipeline. Because it is a copy, inspecting it cannot
corrupt the live ledger.

## Scope of the first version

- Supported key shapes: `Mapping`, `list` and plain formatted keys.
- Nested `Mapping` merges recurse; a nested container that another run
  swapped out is reported as a conflict rather than force-rolled-back.
- Everything runs against in-memory context lists; the demonstration
  pipelines and tests do not write to a real repository.
