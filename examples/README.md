# QueryString credential audit

`Hanami::Utils::QueryString.call` serializes a Ruby hash as one line of
`key=value.inspect` pairs joined by commas. A Symbol key and a String key with
the same name render identically, so an old credential cannot say on its own
which key type each occurrence had.

`Hanami::Utils::QueryString::Audit` reconstructs every Ruby hash that could
have produced a credential line and reconciles them against the receipts that
different receiver machines file over time. The original
`Hanami::Utils::QueryString` output format is left untouched.

## Guarantees

- Values are read by a strict interpreter for the inspect subset only:
  strings, integers, floats, `true`, `false`, `nil` and nested arrays. Ruby
  expressions are never evaluated.
- Original entry order and character ranges are preserved; a `nil` element
  inside a nested array is a provided item, not an absent one.
- Every reconstruction is one Ruby hash: identical keys (same type and same
  literal) may appear only once. Two occurrences named `p` therefore have to be
  one Symbol and one String.
- Later amendments only narrow an occurrence's possible key types; an
  amendment that removes every remaining type is rejected.

## `parse`

```sh
exe/query_string_audit parse 'p="part=1,extra=2",p=["part=1", nil],deopt=nil'
```

Prints the ordered entries (each with both possible key types) and every
hash-valid interpretation, including a check that each rebuilt hash renders
back to the exact original line.

## `reconcile`

Takes JSON from a file or standard input.

- `credential`: the original QueryString line.
- `amendments`: optional map of occurrence index to `symbol`/`string`.
- `type_mappings`: per receiver, maps each business alias to the original key
  type that receiver signs (`symbol` or `string`).
- `receipts`: one object per receiver and submission version. Each claim names:
  - `business_key` — the alias in that receiver's mapping,
  - `occurrence` (one known source) or `occurrences` (the few candidate
    sources a receipt supplies),
  - `single_value` — when true an array source cannot fulfill the alias,
  - optional `value` — the literal the receiver claims to have received.

A claim is fulfilled when one candidate occurrence matches the receiver's key
type, the claimed value (if any) and the single-value rule. The output records
the candidate actually sourced, so every possible result keeps its provenance.

All receipts of one submission are evaluated against one shared
interpretation, so the same occurrence can never be a Symbol for one receiver
and a String for another; conflicting mappings yield no joint solution.

## Worked examples

- `receipts_joint.json` — receiver jia signs Symbol `p` from the array
  (`summary`), receiver yi signs String `p` from the comma string (`detail`):
  jointly possible, the two `p` occurrences are fixed to opposite types.
- `receipts_conflict.json` — both receivers instead draw from the array
  occurrence: each side has an explanation alone, but no single hash satisfies
  both; the command exits `2` with concrete conflict receipts.
- `receipts_amended_conflict.json` — an amendment fixes occurrence 0 to
  Symbol; the receipt that needs it to be String can no longer survive.

```sh
exe/query_string_audit reconcile examples/receipts_joint.json
```

Exit status: `0` at least one joint interpretation exists, `1` malformed
input, `2` no jointly satisfiable interpretation.
