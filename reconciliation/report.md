# GSB1109-PERSONAL-60080 reconciliation

## Bottom line

- A is a BSON Raw regexp: element type 0x0b, pattern `^A$`, options empty.
- B is an ordinary BSON document: element type 0x03. Its canonical extended JSON is identical to A's, so extended JSON alone cannot tell them apart.
- C is a BSON Raw regexp: element type 0x0b, pattern `^A$`, options `m`.
- East and west share one identity decision: BSON element type first, then literal pattern and raw options cstrings. Ruby compile flags are a preview only; this library maps only `i`, `s` and `x`, so empty options and `m` both preview as flags `0`.

## Dispatch

| Table | Cell | Identity | Approval | Stored form | Options |
|---|---|---|---|---|---|
| East | E1 | OCC-A-ORIGINAL | G1 | 0x0b Raw | i |
| West | W1 | OCC-B-ORDINARY-DOC (signed) | none | 0x03 document | (empty in document) |
| West | W2 | OCC-A-ORIGINAL (new copy inserted before the last cell) | G2 | 0x0b Raw | i |
| West | W3 | OCC-C-MULTILINE (signed, stays last) | none | 0x0b Raw | m |

G1 changes the original A's options to `i`, so E1 becomes `i`. W1 is the ordinary document its receipt declares; it is not retyped as A. G2 approves a new copy of A inserted before the last cell, so the west order becomes B (0x03), copy A (0x0b, i), C (0x0b, m). Only that copy follows `i`; C keeps `m`. The copy approval does not rewrite the original's own record.

## Signature-stripped incident

Removing W1's receipt leaves the same 0x03 document bytes. Both attributions reopen with actual BSON:

- as B: reads a 0x03 ordinary document, matching the stored bytes;
- as A: reads a derived copy; the original A is a 0x0b Raw regexp.

`bson/incident_reopen_first_cell_as_a.bson` and `bson/incident_reopen_first_cell_as_b.bson` keep the rest of the west table literal and differ only in the first cell's element type. `bson/incident_parallel_reopen_sample.bson` holds A and B side by side so neither reading silently stands in for the other. Only the original identity is undetermined: the first west cell W1 (key 0) is the single place where the two readings differ in type. If W1 is actually A, the G1 change would also reach it; without approval its bytes stay as signed. Missing evidence: the removed W1 receipt, the occurrence registry binding for W1, and any follow note syncing W1 to A.

## Reorder control

Moving the signed last cell C to the front retypes and overwrites nothing: C stays Raw `m`, W1 stays a 0x03 document, the A copy stays Raw `i`. No unapproved cell changes type because of the move.

## Export certificate

The export lists candidate originals (A or B for the ambiguous family; C as distinct), the established ordinary document B, and true Raw properties read from literal bytes. W1 is carried as an undetermined cell with its missing evidence instead of being silently resolved.

## Files

- `samples.json` - plain JSON record of occurrences, approvals, incident, certificate and checks.
- `bson/*.bson` - literal BSON documents re-readable with this workspace's library.
- `bson/*_value.bytes` - bare literal element value bytes.
- `evidence.json` - byte-level facts, relocation matrix and certificate.
- `reconcile.rb` - reproducible generator.
- `verify.rb` - independent re-read; exits non-zero on mismatch.
- `read_sample.rb` - prints one sample's literal types and raw options.

## Re-read

```
ruby reconciliation/verify.rb
ruby reconciliation/read_sample.rb reconciliation/bson/west_after_new_copy_before_last.bson
```

