# Cabinet relabel verification

Determines, before choosing an output cabinet, whether one single tar format can
preserve every required time field of the whole intake package.

## Inputs

`original_pax.tar` is the faithful intake package retained in the receiving
system. It holds four one-byte regular members (body byte `0x41`, `A`):

| member | required field | original state |
| --- | --- | --- |
| `m0-zero-sec.bin` | mtime | set, 0 s, 0 ns |
| `m0-nsec.bin` | mtime | set, 0 s, 123456789 ns (PAX `mtime=0.123456789`) |
| `atime-undeclared.bin` | atime | not set (extended header has no `atime` key) |
| `atime-explicit-zero.bin` | atime | explicitly set, 0 s, 0 ns (PAX `atime=0`) |

The PAX extended headers are hand-built in `build_original.rb` so that a literal
`atime=0` is physically present; libarchive's own writer suppresses a zero
atime, which is part of what is being tested.

## Run

```
ruby build_original.rb   # (re)create the intake package
ruby audit.rb            # round-trip each candidate and print the verdict
```

The audit uses only `Archive::Reader` / `Archive::Writer` (ffi-libarchive over
libarchive 3.7.4). Each candidate output is reopened and every required field is
compared on three axes: `is_set?`, whole second, nanosecond. Bodies are checked
against the known original byte.

`Entry#mtime_nsec` / `#atime_nsec` are broken in this gem release (the getters
are attached with a 3-argument setter signature), so `audit.rb` reattaches the
real one-argument getters under verification-only names without touching the
library.

## Result on this machine

- USTAR: rejected — `m0-nsec.bin` loses nanosecond precision (`123456789 -> 0`);
  the explicit `atime=0` also comes back unset.
- PAX interchange: preserves both mtimes including nanoseconds, but the explicit
  `atime=0` is written back as not registered (`atime_is_set?` false) even though
  the second getter still reads 0.
- PAX restricted (diagnostic): emits no extended header here, so it loses
  nanoseconds too.

No single format preserves every required field, therefore the stamp is
withheld. Output volumes are in `relabeled/` and are independently reopenable
with `bsdtar -tvf` and `Archive::Reader`.
