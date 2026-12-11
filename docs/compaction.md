# Float Compaction

The `umsgpack.compact` module shrinks a packed MessagePack message by
rewriting double-precision floats (`float64`, 9 bytes) as single-precision
floats (`float32`, 5 bytes) whenever it is safe. Each narrowed float removes 4
bytes; every other part of the message is copied byte for byte, so record
ranges, ordering, integers, strings, maps, and extension data are preserved.

## Safety rules

A double is narrowed to single precision only when all of the following hold:

* its single-precision rounding is still a finite number. A float whose
  single-precision output overflows, or any non-finite input
  (`inf`/`-inf`/`NaN`), keeps its original width;
* it is not individually sealed with `locked`; this also covers signed zeros,
  which keep their sign when narrowed but can be pinned to their original
  width;
* every named group ("seal") that contains it still totals the exact value
  computed from the original finite floats.

Group totals are evaluated on the true values of the original floats with
`math.fsum`, so they are independent of accumulation order and of the
single/double choice of the individual members. Groups may overlap and may
name the same float more than once.

## Example

Three packets whose double values round to `1.0` in single precision, with two
seals auditing the `A+B` and `B+C` totals:

``` python
>>> import umsgpack
>>> from umsgpack import compact
>>> values = [1.0000000298023224, 0.9999999701976776, 1.0000000298023224]
>>> data = umsgpack.packb(values)
>>> len(data)
28
>>> compact_data, plan = compact.compact(data, groups=([0, 1], [1, 2]))
>>> plan.saved_bytes
12
>>> umsgpack.unpackb(compact_data)
[1.0, 1.0, 1.0]
```

Locking the first packet forces every packet to keep its original double
width, because the overlapping seals cannot otherwise be met:

``` python
>>> compact_data, plan = compact.compact(
...     data, groups=([0, 1], [1, 2]), locked=(0,))
>>> plan.single_count
0
>>> compact_data == data
True
```

Integers and other fields in the same message are untouched; only the float
widths change.

## Reusable plans

`plan_compaction()` builds a `CompactPlan` without writing the compact bytes,
and `rewrite_compact()` applies it. A plan can be reused across the many
messages of a batch that share one layout. Planning keeps a single width
assignment in memory at a time, so the temporary working set stays one entry
per float and does not grow with the number of candidate assignments
considered. The rewritten output is standard MessagePack and is read back with
the ordinary `umsgpack.unpackb()`.

``` python
>>> plan = compact.plan_compaction(data, groups=([0, 1], [1, 2]))
>>> compact_data = compact.rewrite_compact(data, plan)
```

`compactb()` packs an object and compacts the result in one call.

## Tie breaking

When several assignments produce the same (shortest) length, the earliest
floats keep their original double width. This makes the output deterministic
and preserves the widest possible representation at the front of the message.

## Exceptions

`IncompatiblePackException` is raised when the input is not one
self-contained packed object (for example, it contains trailing bytes or the
reserved `0xc1` code). `UnsatisfiableSealException` is raised when no width
assignment can satisfy every seal, such as a seal over a non-finite float.

## API

```{eval-rst}
.. automodule:: umsgpack.compact
   :members:
   :member-order: bysource
```

