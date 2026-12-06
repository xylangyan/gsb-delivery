---
layout: sub-navigation
sectionKey: API reference
eleventyNavigation:
    parent: API reference
    order: 3
caption: API reference
title: Resumability
---


## Overview

The ordinary `stream_unzip` API consumes a ZIP in one forward pass. This module adds the offline, read-only pieces needed to reopen an interrupted pass:

- `stream_unzip.resume.index_zip` indexes the original volume.
- `stream_unzip.resume.make_resume_plan` produces a restart recipe for each acknowledgement point, and the smallest local retention set.
- `stream_unzip.resume.verify_resume_plan` replays the plan against the actual original bytes and checks CRCs and the real member end.

This support is limited to ordinary, unencrypted Deflate (method 8) and stored (method 0) members. Encrypted, Deflate64 and BZip2 members are indexed but not resumable; the plan reports which unsupported state is missing.

## Checkpoints

A checkpoint is `Checkpoint(member_index, offset)`, where `offset` counts uncompressed bytes of that member that the receiver has already confirmed. The resumed stream must never emit a byte at or before `offset`.

A checkpoint may also carry the running `crc32` of exactly its first `offset` bytes and an `identity` tuple. The planner fills in missing values from the original volume; the verifier checks any supplied values against the replay rather than trusting them.

## Deflate restarts

A Deflate stream cannot be started at an arbitrary output byte. Restarts happen at Deflate block boundaries. If the block references earlier output, some of the 32 KiB history before that boundary is needed as a dictionary; the plan records only the actually-referenced span. It accounts for these sources:

- history retained locally (counted in `ResumePlan.retained_bytes`);
- history supplied as evidence (`supplied_history` to the verifier);
- history recomputed by restarting at an earlier block;
- empty stored-block boundaries, which need no history at all.

When several checkpoints need the same history, it is counted once. `make_resume_plan(..., budget=...)` marks the plan incomplete if the minimum retained union exceeds the budget instead of silently exceeding it.

## Compressed read-back

`StoredRange(start, end)` names a byte range of the original volume that may be read back. Both offsets are absolute, zero-based and `end` is exclusive. A recipe's `read_ranges` are the only compressed bytes it needs; `plan.evidence_bytes` totals them.

## Member identity and end

Members are identified by their local-header offset, name, compression method, CRC32 and exact data end. A later entry with the same name is a different member. A data descriptor is accepted only when its CRC32 and uncompressed size match bytes actually inflated from this member, so a following same-name member's descriptor cannot be claimed by the previous member.

## Verification

`verify_resume_plan` reads only the plan's ranges from the volume and:

- restarts at the planned block boundary with the planned history;
- reconstructs the member from that block onwards;
- checks the checkpoint's confirmed prefix CRC32;
- continues the CRC32 over the freshly resumed suffix and compares with the member's actual CRC32;
- checks the actual Deflate end equals the member's recorded end.

`supplied_history` lets a receiver say where its bytes came from. Supplied ranges must still be within the plan's retention roster; arbitrary or mismatched bytes are rejected.

## Example

```python
import io
from stream_unzip import resume

with open('original.zip', 'rb') as f:
    index = resume.index_zip(f)

plan = resume.make_resume_plan(
    index,
    checkpoints=[resume.Checkpoint(0, 12345)],
    evidence=[resume.StoredRange(0, index.volume_size)],
    budget=65536,
)

if not plan.complete:
    for failure in plan.unresumable:
        print(failure.explanation)

with open('original.zip', 'rb') as f:
    results = resume.verify_resume_plan(plan, index, f)
for result in results:
    print(result.ok, result.problems)
```
