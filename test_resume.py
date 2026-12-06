"""Tests for the resumability planner and verifier.

The fixtures are built in-memory so the Deflate block boundaries, the
acknowledgement offsets and the supplied evidence ranges are explicit and
reproducible.  A member is always produced by real zlib compression; the
planner is never given synthetic block metadata.
"""

import io
import struct
import unittest
import zlib
from dataclasses import dataclass, field

from stream_unzip import resume, stream_unzip


# ---------------------------------------------------------------------------
# Small, explicit ZIP writer


def raw_deflate(blocks):
    """Compress ``blocks`` as ``(bytes, flush_mode)`` pairs.

    Every pair except the last opens a new Deflate block.  The final pair is
    terminated with ``Z_FINISH`` so the result is a complete raw stream.
    """
    compressobj = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    out = b''
    for data, mode in blocks[:-1]:
        out += compressobj.compress(data) + compressobj.flush(mode)
    data, _mode = blocks[-1]
    out += compressobj.compress(data) + compressobj.flush(zlib.Z_FINISH)
    return out


def zip_bytes(members):
    """Build a non-ZIP64, non-encrypted ZIP.

    ``members`` items are ``(name, compressed_bytes, content, descriptor)``.
    """
    local_parts = []
    central_parts = []
    offset = 0

    for name, compressed, content, descriptor in members:
        encoded_name = name.encode()
        crc32 = zlib.crc32(content) & 0xFFFFFFFF
        flags = 0x08 if descriptor else 0
        compressed_size = 0 if descriptor else len(compressed)
        uncompressed_size = 0 if descriptor else len(content)

        local = (
            b'PK\x03\x04'
            + struct.pack(
                '<HHHHHIIIHH',
                20, flags, 8, 0, 0,
                crc32 if not descriptor else 0,
                compressed_size, uncompressed_size,
                len(encoded_name), 0,
            )
            + encoded_name
            + compressed
        )
        if descriptor:
            local += b'PK\x07\x08' + struct.pack('<III', crc32, len(compressed), len(content))

        central = (
            b'PK\x01\x02'
            + struct.pack(
                '<HHHHHHIIIHHHHHII',
                20, 20, flags, 8, 0, 0,
                crc32, compressed_size, uncompressed_size,
                len(encoded_name), 0, 0, 0, 0, 0,
                offset,
            )
            + encoded_name
        )
        local_parts.append(local)
        central_parts.append(central)
        offset += len(local)

    body = b''.join(local_parts)
    central = b''.join(central_parts)
    end = (
        b'PK\x05\x06'
        + struct.pack('<HHHHIIH', 0, 0, len(members), len(members),
                      len(central), len(body), 0)
    )
    return body + central + end


# ---------------------------------------------------------------------------
# Fixture builders


MARKER = b'MARKER:ABC|'


def case_marker_then_copy():
    """Block 1 is a marker; the second block starts with a long copy.

    ``Z_SYNC_FLUSH`` keeps zlib's match window, so the second block's first
    copy reaches back into block 1.  The acknowledgement sits in the middle
    of that copy and the restart needs only the recent window.
    """
    base = b'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789' * 40
    compressed = raw_deflate([
        (base, zlib.Z_SYNC_FLUSH),
        (base[:200], zlib.Z_SYNC_FLUSH),
        (b'|SIGNED|', zlib.Z_SYNC_FLUSH),
    ])
    content = base + base[:200] + b'|SIGNED|'
    return (zip_bytes([('f.txt', compressed, content, False)]),
            content, base[:200], len(base))


def case_independent_next_block():
    """Block 2 starts exactly at the confirmation boundary and needs no prefix."""
    compressed = raw_deflate([
        (MARKER, zlib.Z_FULL_FLUSH),
        (b'SIGNED-BODY:0123456789', zlib.Z_FULL_FLUSH),
    ])
    content = MARKER + b'SIGNED-BODY:0123456789'
    return zip_bytes([('f.txt', compressed, content, False)]), content, len(MARKER)


def case_history_bases():
    """Two copy blocks reference two different earlier prefixes.

    The later copy at output 1750 references output 1350, which is in the
    middle of this volume.  No single ``Z_FULL_FLUSH``-separated prefix covers
    both, exercising the shared-retention search.
    """
    base = b'abcdefghijklmnopqrstuvwxyz-+*/' * 45
    other = b'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789' * 40
    compressed = raw_deflate([
        (base, zlib.Z_SYNC_FLUSH),
        (base[:200], zlib.Z_SYNC_FLUSH),
        (other[:200], zlib.Z_SYNC_FLUSH),
        (base[:200], zlib.Z_SYNC_FLUSH),
    ])
    content = base + base[:200] + other[:200] + base[:200]
    return zip_bytes([('f.txt', compressed, content, False)]), content


def case_same_name_descriptor():
    """A first member followed by a same-name member with a data descriptor."""
    first_raw = raw_deflate([(b'ORIGINAL-CONTENT', zlib.Z_FULL_FLUSH)])
    second_raw = raw_deflate([(b'SECOND-CONTENT', zlib.Z_FULL_FLUSH)])
    data = zip_bytes([
        ('f.txt', first_raw, b'ORIGINAL-CONTENT', False),
        ('f.txt', second_raw, b'SECOND-CONTENT', True),
    ])
    return data


def case_two_history_bases():
    """A late copy block references a mid-volume prefix.

    The checkpoint is after this late block's start, so the plan must retain
    a window from a location that is neither the member start nor the
    immediately preceding block.
    """
    base = b'abcdefghijklmnopqrstuvwxyz-+*/' * 45
    other = b'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789' * 40
    compressed = raw_deflate([
        (base, zlib.Z_SYNC_FLUSH),
        (base[:200], zlib.Z_SYNC_FLUSH),
        (other[:200], zlib.Z_SYNC_FLUSH),
        (base[:200], zlib.Z_SYNC_FLUSH),
    ])
    content = base + base[:200] + other[:200] + base[:200]
    return zip_bytes([('f.txt', compressed, content, False)]), content, 1750


def case_stored_member():
    content = b'STORED-CONTENT-WITH-NO-COMPRESSION'
    compressed = content
    member = zip_bytes([('s.txt', compressed, content, False)])
    # zip_bytes always writes compression method 8; rewrite method bytes for a
    # stored member (local header at 8, central header offset varies).
    fixed = bytearray(member)
    fixed[8:10] = struct.pack('<H', 0)
    central = fixed.find(b'PK\x01\x02')
    fixed[central + 10:central + 12] = struct.pack('<H', 0)
    return bytes(fixed), content


def index(data):
    return resume.index_zip(io.BytesIO(data))


def retained_data(plan, content):
    return [(0, r.start, r.end, content[r.start:r.end]) for r in plan.retained]


# ---------------------------------------------------------------------------
# Tests


class TestIndex(unittest.TestCase):

    def test_index_marker_then_copy(self):
        data, content, copied, copy_at = case_marker_then_copy()
        idx = index(data)
        member = idx.members[0]
        self.assertEqual(member.name, 'f.txt')
        self.assertEqual(member.compression, 8)
        self.assertEqual(member.uncompressed_size_actual, len(content))
        self.assertGreater(len(member.restart_points), 0)

        copy_block = [
            p for p in member.restart_points
            if p.uncompressed_offset == copy_at and p.needs_history
        ]
        self.assertTrue(copy_block)
        self.assertLess(copy_block[0].history_start, copy_at)
        self.assertEqual(copy_block[0].history_end, copy_at)

    def test_index_data_descriptor_member(self):
        data = case_same_name_descriptor()
        idx = index(data)
        self.assertEqual([m.name for m in idx.members], ['f.txt', 'f.txt'])
        self.assertFalse(idx.members[0].uses_data_descriptor)
        self.assertTrue(idx.members[1].uses_data_descriptor)
        self.assertEqual(idx.members[0].data_end, idx.members[1].local_header_offset)

    def test_index_stored_member(self):
        data, content = case_stored_member()
        idx = index(data)
        member = idx.members[0]
        self.assertEqual(member.compression, 0)
        self.assertTrue(member.resumable)
        self.assertEqual(member.data_end - member.data_offset, len(content))


class TestPlanning(unittest.TestCase):

    def test_restart_inside_copy_requires_prior_window(self):
        data, content, copied, copy_at = case_marker_then_copy()
        idx = index(data)
        checkpoint_offset = copy_at + 60
        member = idx.members[0]
        copy_block = [
            p for p in member.restart_points
            if p.uncompressed_offset == copy_at and p.needs_history
        ][0]
        evidence = [resume.StoredRange(
            member.data_offset + copy_block.byte_offset, member.data_end)]
        plan = resume.make_resume_plan(
            idx,
            [resume.Checkpoint(0, checkpoint_offset)],
            evidence=evidence,
        )
        self.assertTrue(plan.complete)
        self.assertEqual(len(plan.recipes), 1)
        recipe = plan.recipes[0]

        # The confirmation point is inside the copy.  The restart may begin
        # before it, but the emitted suffix must start after it.
        self.assertEqual(recipe.restart.uncompressed_offset, copy_at)
        self.assertGreaterEqual(recipe.resume_offset, checkpoint_offset)
        self.assertTrue(recipe.needs_history)
        self.assertLess(recipe.history_start, recipe.history_end)
        self.assertEqual(recipe.history_end, copy_at)
        # Only a recent window, not the whole prefix, needs to be retained.
        self.assertLessEqual(
            plan.retained_bytes,
            copy_at - min(p.history_start for p in idx.members[0].restart_points
                          if p.uncompressed_offset == copy_at and p.needs_history))

    def test_independent_block_at_boundary_needs_no_local_prefix(self):
        data, content, boundary = case_independent_next_block()
        idx = index(data)
        plan = resume.make_resume_plan(
            idx,
            [resume.Checkpoint(0, boundary)],
            evidence=[resume.StoredRange(0, len(data))],
        )
        recipe = plan.recipes[0]
        member = idx.members[0]
        boundary_blocks = [
            p for p in member.restart_points if p.uncompressed_offset == boundary]

        # The block that starts exactly at the boundary is self-contained, so
        # there is no need to retain the previous block's body.
        self.assertEqual(recipe.restart.uncompressed_offset, boundary)
        self.assertEqual(recipe.restart.byte_offset, boundary_blocks[-1].byte_offset)
        self.assertFalse(recipe.needs_history)
        self.assertEqual(plan.retained_bytes, 0)
        # The read-back range is a suffix of the member's compressed data.
        self.assertGreaterEqual(recipe.read_ranges[0].start, member.data_offset)

    def test_another_checkpoint_with_readback_but_tight_budget(self):
        data, content = case_history_bases()
        idx = index(data)
        member = idx.members[0]
        # Only the late copy region is approved for read-back.
        late_points = [
            p for p in member.restart_points
            if p.uncompressed_offset >= 1750 and p.needs_history
        ]
        self.assertTrue(late_points)
        evidence = [resume.StoredRange(
            member.data_offset + late_points[0].byte_offset, member.data_end)]

        checkpoints = [resume.Checkpoint(0, 1800), resume.Checkpoint(0, 1900)]
        plan = resume.make_resume_plan(idx, checkpoints, evidence=evidence, budget=400)
        self.assertTrue(plan.complete)
        self.assertEqual(plan.retained_bytes, 400)
        # Both checkpoints share the same retained history.
        self.assertEqual(len(plan.recipes), 2)
        self.assertEqual(
            {tuple(r.retained) for r in plan.recipes},
            {(resume.RetainedRange(1350, 1750),)},
        )

        tighter = resume.make_resume_plan(idx, checkpoints, evidence=evidence, budget=399)
        self.assertFalse(tighter.complete)
        self.assertIn('retention budget exceeded', tighter.unresumable[0].explanation)

    def test_second_ack_needs_one_shared_window(self):
        data, content, late_boundary = case_two_history_bases()
        idx = index(data)
        member = idx.members[0]
        late_block = [
            p for p in member.restart_points
            if p.uncompressed_offset == late_boundary and p.needs_history
        ][0]
        evidence = [resume.StoredRange(
            member.data_offset + late_block.byte_offset, member.data_end)]
        checkpoints = [
            resume.Checkpoint(0, late_boundary + 50),
            resume.Checkpoint(0, len(content) - 80),
        ]
        plan = resume.make_resume_plan(
            idx, checkpoints, evidence=evidence, budget=400)
        self.assertTrue(plan.complete)
        self.assertEqual(plan.retained_bytes, 400)
        self.assertEqual(plan.retained, (resume.RetainedRange(1350, 1750),))
        self.assertEqual(
            [r.retained for r in plan.recipes],
            [(resume.RetainedRange(1350, 1750),)] * 2,
        )

        results = resume.verify_resume_plan(
            plan, idx, io.BytesIO(data), retained_data=retained_data(plan, content))
        self.assertTrue(all(r.ok for r in results), [r.problems for r in results])

        # The same plan, one byte below the shared minimum, must report a
        # shortage rather than quietly retain more or emit confirmed bytes.
        too_tight = resume.make_resume_plan(
            idx, checkpoints, evidence=evidence, budget=399)
        self.assertFalse(too_tight.complete)
        self.assertEqual(too_tight.unresumable[0].missing_state,
                         ('retention budget exceeded: need 400 bytes, budget 399',))

    def test_missing_evidence_reports_exact_ranges(self):
        data, content, copied, copy_at = case_marker_then_copy()
        idx = index(data)
        plan = resume.make_resume_plan(
            idx,
            [resume.Checkpoint(0, copy_at + 60)],
            evidence=[resume.StoredRange(len(data) - 10, len(data))],
        )
        self.assertFalse(plan.complete)
        missing = plan.unresumable[0].missing_compressed
        self.assertTrue(missing)
        self.assertIn(
            idx.members[0].data_offset,
            [r.start for r in missing],
        )

    def test_supplied_prefix_evidence_is_not_local_retention(self):
        data, content, late_boundary = case_two_history_bases()
        idx = index(data)
        member = idx.members[0]
        late_block = [
            p for p in member.restart_points
            if p.uncompressed_offset == late_boundary and p.needs_history
        ][0]
        evidence = [resume.StoredRange(
            member.data_offset + late_block.byte_offset, member.data_end)]
        history = resume.RetainedRange(late_block.history_start, late_block.history_end)

        local = resume.make_resume_plan(
            idx, [resume.Checkpoint(0, late_boundary + 50)], evidence=evidence)
        self.assertEqual(local.retained_bytes, history.length)

        supplied = resume.make_resume_plan(
            idx, [resume.Checkpoint(0, late_boundary + 50)],
            evidence=evidence, supplied_history=[history])
        self.assertEqual(supplied.retained_bytes, 0)
        self.assertEqual(supplied.recipes[0].retained, ())
        results = resume.verify_resume_plan(
            supplied, idx, io.BytesIO(data),
            supplied_history=[(
                member.index, history.start, history.end,
                content[history.start:history.end])])
        self.assertTrue(results[0].ok, results[0].problems)

        # If the receiver does not actually deliver that prefix, verification
        # must fail rather than fall back to locally retained bytes.
        missing = resume.verify_resume_plan(supplied, idx, io.BytesIO(data))
        self.assertFalse(missing[0].ok)

    def test_checkpoint_at_member_end_is_complete(self):
        data, content, boundary = case_independent_next_block()
        idx = index(data)
        plan = resume.make_resume_plan(
            idx, [resume.Checkpoint(0, len(content))], evidence=[])
        self.assertTrue(plan.complete)
        results = resume.verify_resume_plan(plan, idx, io.BytesIO(data))
        self.assertTrue(results[0].ok, results[0].problems)
        self.assertEqual(results[0].bytes_after_ack, 0)
        self.assertEqual(results[0].actual_end, idx.members[0].data_end)

    def test_bad_supplied_checkpoint_fields_are_reported(self):
        data, content, boundary = case_independent_next_block()
        idx = index(data)
        member = idx.members[0]
        for checkpoint, expected in [
            (resume.Checkpoint(0, 5, crc32=0xFFFFFFFF), 'CRC32'),
            (resume.Checkpoint(0, 5, identity=('wrong',)), 'identity'),
            (resume.Checkpoint(0, len(content) + 1), 'exceeds'),
        ]:
            plan = resume.make_resume_plan(
                idx, [checkpoint], evidence=[resume.StoredRange(0, len(data))])
            self.assertFalse(plan.complete)
            self.assertIn(expected, plan.unresumable[0].explanation)

    def test_empty_deflate_member_is_already_complete(self):
        compressed = raw_deflate([(b'', zlib.Z_FULL_FLUSH)])
        data = zip_bytes([('empty.txt', compressed, b'', False)])
        idx = index(data)
        self.assertEqual(idx.members[0].uncompressed_size_actual, 0)
        plan = resume.make_resume_plan(
            idx, [resume.Checkpoint(0, 0)], evidence=[])
        self.assertTrue(plan.complete)
        results = resume.verify_resume_plan(plan, idx, io.BytesIO(data))
        self.assertTrue(results[0].ok, results[0].problems)
        self.assertEqual(results[0].bytes_after_ack, 0)

    def test_unsupported_member_reports_missing_state(self):
        with open('fixtures/7za_17_4_deflate64.zip', 'rb') as f:
            idx = resume.index_zip(f)
        plan = resume.make_resume_plan(
            idx, [resume.Checkpoint(0, 10)],
            evidence=[resume.StoredRange(0, idx.volume_size)])
        self.assertFalse(plan.complete)
        self.assertIn('unsupported compression method 9',
                      plan.unresumable[0].explanation)

        with open('fixtures/infozip_3_0_password.zip', 'rb') as f:
            idx = resume.index_zip(f)
        plan = resume.make_resume_plan(
            idx, [resume.Checkpoint(0, 10)],
            evidence=[resume.StoredRange(0, idx.volume_size)])
        self.assertFalse(plan.complete)
        self.assertIn('encrypted', plan.unresumable[0].explanation)

    def test_stored_member_restarts_exactly_at_ack(self):
        data, content = case_stored_member()
        idx = index(data)
        plan = resume.make_resume_plan(
            idx,
            [resume.Checkpoint(0, 5)],
            evidence=[resume.StoredRange(0, len(data))],
        )
        recipe = plan.recipes[0]
        self.assertEqual(recipe.resume_offset, 5)
        self.assertFalse(recipe.needs_history)
        self.assertEqual(plan.retained_bytes, 0)


class TestVerification(unittest.TestCase):

    def test_verifies_marker_then_copy(self):
        data, content, copied, copy_at = case_marker_then_copy()
        idx = index(data)
        plan = resume.make_resume_plan(
            idx,
            [resume.Checkpoint(0, copy_at + 60)],
            evidence=[resume.StoredRange(0, len(data))],
        )
        results = resume.verify_resume_plan(
            plan, idx, io.BytesIO(data), retained_data=retained_data(plan, content))
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].ok, results[0].problems)
        self.assertEqual(results[0].bytes_after_ack,
                         len(content) - (copy_at + 60))

    def test_verifier_rejects_corrupted_confirm_prefix(self):
        data, content, copied, copy_at = case_marker_then_copy()
        idx = index(data)
        plan = resume.make_resume_plan(
            idx,
            [resume.Checkpoint(0, copy_at + 60, identity=idx.members[0].identity)],
            evidence=[resume.StoredRange(0, len(data))],
        )
        corrupted = bytearray(data)
        # A byte inside the confirmed prefix of the member.
        corrupted[idx.members[0].data_offset + 1] ^= 0x01
        results = resume.verify_resume_plan(
            plan, idx, io.BytesIO(bytes(corrupted)),
            retained_data=retained_data(plan, content))
        self.assertFalse(results[0].ok)
        self.assertTrue(any('CRC32' in p for p in results[0].problems))

    def test_descriptor_belongs_to_its_own_same_name_member(self):
        data = case_same_name_descriptor()
        idx = index(data)
        first, second = idx.members
        self.assertEqual(first.data_end, second.local_header_offset)
        self.assertEqual(second.data_end - second.data_offset, 14)
        self.assertTrue(second.uses_data_descriptor)
        # The second entry's descriptor is not the first entry's, even though
        # its data and descriptor follow immediately in the volume.
        plan = resume.make_resume_plan(
            idx, [resume.Checkpoint(1, 3, identity=second.identity)],
            evidence=[resume.StoredRange(0, len(data))])
        results = resume.verify_resume_plan(plan, idx, io.BytesIO(data))
        self.assertTrue(results[0].ok, results[0].problems)
        self.assertEqual(results[0].actual_end, second.data_end)

    def test_verifier_rejects_same_name_neighbour_data(self):
        data = case_same_name_descriptor()
        idx = index(data)
        first = idx.members[0]
        plan = resume.make_resume_plan(
            idx,
            [resume.Checkpoint(0, 5, identity=first.identity)],
            evidence=[resume.StoredRange(0, len(data))],
        )
        # Swap the first member's compressed bytes for the later same-name
        # entry.  The identity/end checks must reject it.
        corrupted = bytearray(data)
        second = idx.members[1]
        first_len = first.data_end - first.data_offset
        second_len = second.data_end - second.data_offset
        replacement = data[second.data_offset:second.data_end]
        corrupted[first.data_offset:first.data_offset + first_len] = replacement
        results = resume.verify_resume_plan(
            plan, idx, io.BytesIO(bytes(corrupted)))
        self.assertFalse(results[0].ok)

    def test_verifier_requires_crc_for_suffix_continuation(self):
        data, content, copied, copy_at = case_marker_then_copy()
        idx = index(data)
        checkpoint = resume.Checkpoint(0, copy_at + 60)
        plan = resume.make_resume_plan(
            idx, [checkpoint], evidence=[resume.StoredRange(0, len(data))])
        # The plan fills in the CRC; a plan with it stripped must not verify.
        stripped = resume.ResumePlan(
            members=plan.members,
            checkpoints=tuple(
                resume.Checkpoint(c.member_index, c.offset, c.label, None, c.identity)
                for c in plan.checkpoints),
            recipes=tuple(
                resume.RestartRecipe(
                    checkpoint=resume.Checkpoint(
                        r.checkpoint.member_index, r.checkpoint.offset,
                        r.checkpoint.label, None, r.checkpoint.identity),
                    member_index=r.member_index, member_name=r.member_name,
                    resume_offset=r.resume_offset, restart=r.restart,
                    needs_history=r.needs_history,
                    history_start=r.history_start, history_end=r.history_end,
                    history_source=r.history_source, read_ranges=r.read_ranges,
                    retained=r.retained, checks=r.checks,
                ) for r in plan.recipes),
            unresumable=plan.unresumable,
            retained=plan.retained, retained_bytes=plan.retained_bytes,
            evidence_bytes=plan.evidence_bytes,
            allowed_history=plan.allowed_history,
            extra_history=plan.extra_history,
        )
        results = resume.verify_resume_plan(
            stripped, idx, io.BytesIO(data), retained_data=retained_data(plan, content))
        self.assertFalse(results[0].ok)

    def test_verifier_rejects_supplied_history_outside_roster(self):
        data, content, copied, copy_at = case_marker_then_copy()
        idx = index(data)
        member = idx.members[0]
        copy_block = [
            p for p in member.restart_points
            if p.uncompressed_offset == copy_at and p.needs_history
        ][0]
        evidence = [resume.StoredRange(
            member.data_offset + copy_block.byte_offset, member.data_end)]
        plan = resume.make_resume_plan(
            idx,
            [resume.Checkpoint(0, copy_at + 60)],
            evidence=evidence,
            allowed_history=[resume.RetainedRange(0, 1)],
        )
        # The plan is allowed to retain only one byte, far less than the
        # window the copy needs.  Supplying the real window must not bypass
        # that roster.
        # Supplied history that extends beyond anything the plan permits must
        # be rejected, even though its length matches the needed window.
        supplied_start = max(0, copy_block.history_start - 1)
        with self.assertRaises(resume.EvidenceError):
            resume.verify_resume_plan(
                plan, idx, io.BytesIO(data),
                supplied_history=[(
                    member.index, supplied_start, copy_block.history_end,
                    content[supplied_start:copy_block.history_end])])

    def test_verifies_independent_next_block(self):
        data, content, boundary = case_independent_next_block()
        idx = index(data)
        plan = resume.make_resume_plan(
            idx, [resume.Checkpoint(0, boundary)],
            evidence=[resume.StoredRange(0, len(data))])
        results = resume.verify_resume_plan(plan, idx, io.BytesIO(data))
        self.assertTrue(results[0].ok, results[0].problems)

    def test_verifies_stored_member(self):
        data, content = case_stored_member()
        idx = index(data)
        plan = resume.make_resume_plan(
            idx, [resume.Checkpoint(0, 5)],
            evidence=[resume.StoredRange(0, len(data))])
        results = resume.verify_resume_plan(plan, idx, io.BytesIO(data))
        self.assertTrue(results[0].ok, results[0].problems)


class TestExistingStreamingApiUsesOriginalOrder(unittest.TestCase):

    def test_stream_unzip_order_matches_plan_member_order(self):
        data, content, copied, copy_at = case_marker_then_copy()
        # The ordinary first-pass use of stream_unzip is unchanged.
        seen = []
        for name, size, chunks in stream_unzip(iter([data])):
            seen.append((name, b''.join(chunks)))
        self.assertEqual(seen, [(b'f.txt', content)])

        idx = index(data)
        self.assertEqual([m.name.encode() for m in idx.members], [name for name, _ in seen])


if __name__ == '__main__':
    unittest.main()
