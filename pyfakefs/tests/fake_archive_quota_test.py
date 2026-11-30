# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Regression tests for an offline archiver running on two independently
quota'd mount points.

The archiver uses ``open``/``link``/``rename``/``unlink`` and append writes,
and may keep descriptors of old archive entries around.  Per-interface tests
make it hard to see *which* operation first gets the free space or the old
contents wrong, so these tests drive a small, repeatable operation table and
check the state after every single step.

Expectations are computed by :class:`_ArchiveOracle`, a deliberately simple
in-memory POSIX ledger, from the replayed operations only.  The fake
filesystem's ``stat`` and ``disk_usage`` are read solely as the *observed*
values to compare against; they are never used as the source of an
expectation.  On the first mismatch the assertion message reports:

* the first operation that diverges,
* the byte difference (actual - expected) on *each* mount,
* what every still-open descriptor can still read, and
* the shortest prefix of the table that reproduces the failure starting from
  two empty mount points.

Nothing here touches a real disk: only in-memory ``FakeFilesystem`` objects
are used.

The scenarios drive the unbuffered descriptor API (``os.open``/``os.write``
with ``O_APPEND``) rather than the buffered ``open()`` built-in.  A buffered
text or binary stream defers its quota check to flush/close, so a write that
overfills the mount would appear to succeed and only fail when the handle is
shut; the raw descriptor API applies the per-write ``ENOSPC`` immediately,
which is what makes each step's return value and post-state independently
checkable.  It also models an archiver that keeps long-lived descriptors open
across many ``link``/``rename``/``unlink`` operations.
"""

import errno
import os
import unittest

from pyfakefs import fake_filesystem, fake_os
from pyfakefs.tests.test_utils import TestCase

COLD = "/cold"
HOT = "/hot"
# Both mounts share the same small quota; sizes below are chosen so the cold
# mount ends with exactly one free byte before the append attempts.
TOTAL = 16

OLD_BODY = b"OLD01"  # 5 bytes
NEW_BODY = b"N" * 10  # 10 bytes -> cold holds 15, 1 byte free
FIT = b"x"  # exactly the one free byte
OVER = b"xx"  # one byte too many

# Scenario B contents.
SRC_BODY = b"BBBB"  # 4 bytes on COLD
HOT_ONE = b"H"  # 1 byte
TARGET_BODY = b"TTTTTT"  # 6 bytes
FILL_BODY = b"z" * 8  # HOT then holds 15, 1 byte free


class _Node:
    """A single inode in the reference ledger.

    Hard links alias the same node, so ``nlink`` counts directory entries and
    ``open_count`` counts held descriptors.  Space is charged once per node and
    is only releasable once both reach zero.
    """

    def __init__(self, dev, data):
        self.dev = dev
        self.data = data
        self.size = len(data)
        self.nlink = 1
        self.open_count = 0


class _ArchiveOracle:
    """Independent POSIX bookkeeping for the archiver scenarios."""

    def __init__(self):
        self.used = {COLD: 0, HOT: 0}
        self.files = {}  # path -> _Node (hard links share a node)
        self.open_files = {}  # descriptor variable -> _Node
        self.all_paths = set()  # every name that ever appeared

    def _dev_of(self, path):
        if path == COLD or path.startswith(COLD + "/"):
            return COLD
        return HOT

    def _charge(self, dev, amount):
        if self.used[dev] + amount > TOTAL:
            raise AssertionError("reference ledger overflowed its quota")
        self.used[dev] += amount

    def _release_if_orphaned(self, node):
        # Correct POSIX: space is only releasable with no names *and* no
        # descriptors left.
        if node.nlink == 0 and node.open_count == 0:
            self.used[node.dev] -= node.size

    def mk(self, path, data):
        """Create (or truncate) a file, write ``data`` and close it."""
        dev = self._dev_of(path)
        if path in self.files:
            old = self.files[path]
            old.nlink -= 1
            self._release_if_orphaned(old)
        node = _Node(dev, data)
        self._charge(dev, len(data))
        self.files[path] = node
        self.all_paths.add(path)
        return None

    def link(self, old_path, new_path):
        # An existing destination is rejected before the cross-device check,
        # matching the kernel's EEXIST-before-EXDEV precedence.
        if new_path in self.files:
            return errno.EEXIST
        if self._dev_of(old_path) != self._dev_of(new_path):
            return errno.EXDEV
        node = self.files[old_path]
        node.nlink += 1
        self.files[new_path] = node
        self.all_paths.add(new_path)
        return None

    def open(self, path, var):
        node = self.files[path]
        node.open_count += 1
        self.open_files[var] = node
        return None

    def append_write(self, var, data):
        node = self.open_files[var]
        if self.used[node.dev] + len(data) > TOTAL:
            return errno.ENOSPC
        node.data += data
        node.size += len(data)
        self.used[node.dev] += len(data)
        return None

    def read(self, var):
        return self.open_files[var].data

    def unlink(self, path):
        node = self.files.pop(path)
        node.nlink -= 1
        self._release_if_orphaned(node)
        return None

    def rename(self, old_path, new_path):
        if self._dev_of(old_path) != self._dev_of(new_path):
            # A cross-device rename must fail atomically and change neither
            # confirmed contents nor quota on either mount.
            return errno.EXDEV
        if new_path in self.files and self.files[new_path] is not self.files[old_path]:
            target = self.files.pop(new_path)
            target.nlink -= 1
            self._release_if_orphaned(target)
        node = self.files.pop(old_path)
        self.files[new_path] = node
        self.all_paths.add(new_path)
        return None

    def close(self, var):
        node = self.open_files.pop(var)
        node.open_count -= 1
        self._release_if_orphaned(node)
        return None


def _render(op):
    kind = op[0]
    rest = []
    for arg in op[1:]:
        if isinstance(arg, (bytes, bytearray)):
            rest.append(repr(bytes(arg)) if len(arg) <= 4 else f"<{len(arg)}B>")
        else:
            rest.append(repr(arg))
    return f"{kind}({', '.join(rest)})"


def _try(call):
    try:
        call()
    except OSError as exc:
        return exc.errno
    return None


def _read_descriptor(fakeos, fd):
    try:
        fakeos.lseek(fd, 0, os.SEEK_SET)
        return fakeos.read(fd, 1 << 16)
    except OSError as exc:
        return f"errno {exc.errno}"


def run_program(fs, fakeos, program):
    """Replay ``program`` on the fake FS while mirroring it in the oracle.

    Raises :class:`AssertionError` at the first operation whose result or
    post-state differs from the reference ledger.  The message carries the
    shortest replayable prefix, both mounts' byte deltas and each held
    descriptor's readable contents.
    """
    oracle = _ArchiveOracle()
    fake_fds = {}  # descriptor variable -> open fake fd
    closed_fds = {}  # descriptor variable -> closed fake fd number
    readable_vars = set()  # variables opened for reading
    history = []

    def fail(index, op, detail):
        raise AssertionError(
            _mismatch_message(
                index,
                op,
                history,
                fakeos,
                fs,
                oracle,
                fake_fds,
                closed_fds,
                readable_vars,
                detail,
            )
        )

    for index, op in enumerate(program):
        history.append(_render(op))
        kind = op[0]

        if kind == "mk":
            _, path, data = op
            expected_err = oracle.mk(path, data)
            fd = fakeos.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o666)
            written = fakeos.write(fd, data)
            assert written == len(data)
            fakeos.close(fd)
            actual_err = None
        elif kind == "link":
            _, old_path, new_path = op
            expected_err = oracle.link(old_path, new_path)
            actual_err = _try(lambda: fakeos.link(old_path, new_path))
        elif kind == "open_ro":
            _, path, var = op
            expected_err = oracle.open(path, var)
            fake_fds[var] = fakeos.open(path, os.O_RDONLY)
            readable_vars.add(var)
            actual_err = None
        elif kind == "open_append":
            _, path, var = op
            expected_err = oracle.open(path, var)
            fake_fds[var] = fakeos.open(path, os.O_WRONLY | os.O_APPEND)
            actual_err = None
        elif kind == "write":
            _, var, data = op
            expected_err = oracle.append_write(var, data)
            actual_err = _try(lambda: fakeos.write(fake_fds[var], data))
        elif kind == "read_check":
            _, var = op
            actual_data = _read_descriptor(fakeos, fake_fds[var])
            if actual_data != oracle.read(var):
                fail(
                    index,
                    op,
                    f"descriptor {var!r} read {actual_data!r}, expected "
                    f"{oracle.read(var)!r}",
                )
            continue
        elif kind == "unlink":
            _, path = op
            expected_err = oracle.unlink(path)
            actual_err = _try(lambda: fakeos.unlink(path))
        elif kind == "rename":
            _, old_path, new_path = op
            expected_err = oracle.rename(old_path, new_path)
            actual_err = _try(lambda: fakeos.rename(old_path, new_path))
        elif kind == "close":
            _, var = op
            expected_err = oracle.close(var)
            closed_fd = fake_fds.pop(var)
            closed_fds[var] = closed_fd
            actual_err = _try(lambda: fakeos.close(closed_fd))
        elif kind == "read_badfd":
            _, var = op
            if var in oracle.open_files:
                fail(index, op, f"oracle still holds descriptor {var!r}")
            actual_err = _try(lambda: fakeos.read(closed_fds[var], 1 << 16))
            if actual_err != errno.EBADF:
                fail(
                    index,
                    op,
                    f"closed descriptor read gave errno {actual_err}, expected EBADF",
                )
            continue
        else:  # pragma: no cover - defensive, the table is internal
            raise AssertionError(f"unknown op {kind!r}")

        if actual_err != expected_err:
            fail(
                index,
                op,
                f"call returned errno {actual_err}, expected errno {expected_err}",
            )

        # Post-state: names, sizes, held descriptor contents, per-mount quota.
        for path in oracle.all_paths:
            actual_exists = fakeos.path.exists(path)
            expected_exists = path in oracle.files
            if actual_exists != expected_exists:
                detail = (
                    f"{path!r} unexpectedly missing"
                    if expected_exists
                    else f"{path!r} unexpectedly present"
                )
                fail(index, op, detail)

        for path, node in oracle.files.items():
            actual_size = fakeos.stat(path).st_size
            if actual_size != node.size:
                fail(index, op, f"{path!r} size {actual_size}, expected {node.size}")

        for var in sorted(readable_vars):
            if var not in oracle.open_files:
                continue
            node = oracle.open_files[var]
            actual_data = _read_descriptor(fakeos, fake_fds[var])
            if actual_data != node.data:
                fail(
                    index,
                    op,
                    f"held descriptor {var!r} reads {actual_data!r}, "
                    f"expected {node.data!r}",
                )

        actual_used = {
            COLD: fs.get_disk_usage(COLD).used,
            HOT: fs.get_disk_usage(HOT).used,
        }
        for mount in (COLD, HOT):
            if actual_used[mount] != oracle.used[mount]:
                fail(
                    index,
                    op,
                    f"{mount} used {actual_used[mount]} bytes, expected "
                    f"{oracle.used[mount]}",
                )


def _mismatch_message(
    index, op, history, fakeos, fs, oracle, fake_fds, closed_fds, readable_vars, detail
):
    actual_used = {
        COLD: fs.get_disk_usage(COLD).used,
        HOT: fs.get_disk_usage(HOT).used,
    }
    cold_delta = actual_used[COLD] - oracle.used[COLD]
    hot_delta = actual_used[HOT] - oracle.used[HOT]

    descriptor_lines = []
    for var in sorted(readable_vars):
        if var in oracle.open_files:
            node = oracle.open_files[var]
            actual_data = _read_descriptor(fakeos, fake_fds[var])
            descriptor_lines.append(
                f"  {var}: actual {actual_data!r}, expected {node.data!r}"
            )
        elif var in closed_fds:
            descriptor_lines.append(f"  {var}: closed (expected unavailable)")
    if not descriptor_lines:
        descriptor_lines.append("  (no readable descriptors held)")

    prefix = "\n  ".join(history)
    return (
        f"first mismatch at step {index}: {_render(op)}\n"
        f"reason: {detail}\n"
        f"per-mount byte delta (actual - expected): "
        f"cold={cold_delta}, hot={hot_delta}\n"
        f"expected used: cold={oracle.used[COLD]}, hot={oracle.used[HOT]}; "
        f"actual used: cold={actual_used[COLD]}, hot={actual_used[HOT]}\n"
        f"held descriptors:\n" + "\n".join(descriptor_lines) + "\n"
        f"shortest replay from empty mounts:\n  {prefix}"
    )


def _make_filesystem():
    fs = fake_filesystem.FakeFilesystem(path_separator="/")
    fs.add_mount_point(COLD, TOTAL)
    fs.add_mount_point(HOT, TOTAL)
    return fs, fake_os.FakeOsModule(fs)


def _cold_setup_program():
    """Old body with a hard link and a held descriptor, then a new body that
    leaves exactly one free byte on the cold mount."""
    return [
        ("mk", f"{COLD}/old", OLD_BODY),
        ("link", f"{COLD}/old", f"{COLD}/link"),
        ("open_ro", f"{COLD}/old", "oldfd"),
        ("mk", f"{COLD}/new", NEW_BODY),
    ]


def _cold_append_and_replace_program(append_first):
    """The shared tail: a fitting vs. one-byte-too-many append (in either
    order), a cross-device replace attempt, then a same-disk replace."""
    fit_op = ("write", "appfd", FIT)
    over_op = ("write", "appfd", OVER)
    appends = [fit_op, over_op] if append_first else [over_op, fit_op]
    return [
        ("open_append", f"{COLD}/new", "appfd"),
        *appends,
        ("close", "appfd"),
        ("rename", f"{COLD}/new", f"{HOT}/newh"),
        ("rename", f"{COLD}/link", f"{COLD}/new"),
    ]


class ArchiveQuotaRegressionTest(TestCase):
    def setUp(self):
        # Two routes that interleave the fitting/overflow append differently.
        self.routes = []
        for append_first in (True, False):
            program = _cold_setup_program() + _cold_append_and_replace_program(
                append_first
            )
            self.routes.append(("fit-first" if append_first else "over-first", program))

    def test_append_fit_and_overflow_ordering_converges(self):
        # Up to and including the appends both orderings must leave the cold
        # mount exactly full, with the fit write accepted and the overflow
        # write rejected regardless of order.
        end_states = []
        for label, full_program in self.routes:
            with self.subTest(route=label):
                fs, fakeos = _make_filesystem()
                prefix = [
                    op
                    for op in full_program
                    if op[0]
                    in {"mk", "link", "open_ro", "open_append", "write", "close"}
                ]
                run_program(fs, fakeos, prefix)
                end_states.append(
                    (
                        fs.get_disk_usage(COLD).used,
                        fakeos.stat(f"{COLD}/new").st_size,
                    )
                )
        self.assertEqual(end_states[0], end_states[1])
        self.assertEqual((TOTAL, len(NEW_BODY) + len(FIT)), end_states[0])

    def test_named_entries_and_same_disk_replace_accounting(self):
        # While at least one name (and the descriptor) remains, the ledger
        # must match: hard links share quota, and replacing the new body with
        # the linked old body refunds exactly the new body's bytes.
        for label, program in self.routes:
            with self.subTest(route=label):
                fs, fakeos = _make_filesystem()
                run_program(fs, fakeos, program)
                self.assertEqual(len(OLD_BODY), fs.get_disk_usage(COLD).used)
                self.assertEqual(0, fs.get_disk_usage(HOT).used)

    def test_held_descriptor_reads_while_names_remain(self):
        for label, program in self.routes:
            with self.subTest(route=label):
                fs, fakeos = _make_filesystem()
                run_program(fs, fakeos, program + [("read_check", "oldfd")])

    def test_cross_device_link_is_atomic(self):
        # link() across mounts is rejected (EXDEV) without creating the name
        # or touching either mount's quota; an existing target is untouched.
        fs, fakeos = _make_filesystem()
        program = [
            ("mk", f"{COLD}/src", SRC_BODY),
            ("mk", f"{HOT}/t", TARGET_BODY),
            ("link", f"{COLD}/src", f"{HOT}/t"),
        ]
        run_program(fs, fakeos, program)
        self.assertEqual(len(SRC_BODY), fs.get_disk_usage(COLD).used)
        self.assertEqual(len(TARGET_BODY), fs.get_disk_usage(HOT).used)

    def test_closed_descriptor_is_badfd_and_named_quota_kept(self):
        # Closing the held descriptor while a name still exists must not free
        # anything and must make the descriptor unusable.
        fs, fakeos = _make_filesystem()
        program = _cold_setup_program() + [
            ("close", "oldfd"),
            ("read_badfd", "oldfd"),
        ]
        run_program(fs, fakeos, program)
        # Both the linked old body and the separately written new body remain.
        self.assertEqual(len(OLD_BODY) + len(NEW_BODY), fs.get_disk_usage(COLD).used)

    @unittest.expectedFailure
    def test_space_is_held_until_last_descriptor_closes(self):
        # Full cold-archiver route across all three moments: both names
        # present, only the descriptor left, then descriptor closed.
        #
        # Known pyfakefs limitation: remove_entry() refunds a node's bytes as
        # soon as its last *name* goes away, ignoring open descriptors, while
        # the descriptor keeps returning the old bytes.  The oracle pins the
        # correct hold-until-close behavior, so this currently fails at the
        # "descriptor only" step with a negative cold byte delta.
        for label, setup_program in self.routes:
            with self.subTest(route=label):
                fs, fakeos = _make_filesystem()
                program = setup_program + [
                    ("unlink", f"{COLD}/old"),
                    ("read_check", "oldfd"),
                    ("unlink", f"{COLD}/new"),
                    ("read_check", "oldfd"),
                    ("close", "oldfd"),
                    ("read_badfd", "oldfd"),
                ]
                run_program(fs, fakeos, program)

    @unittest.expectedFailure
    def test_cross_device_rename_changes_nothing_on_failure(self):
        # A cross-device rename onto an existing target while the other mount
        # is nearly full must fail with EXDEV and leave both the confirmed
        # contents and the quotas of both mounts untouched.
        #
        # Known pyfakefs limitation: rename() removes the existing target
        # before checking that the source and destination live on different
        # devices, so the failed call destroys the target and refunds its
        # bytes.  The oracle pins atomic failure, so this currently fails at
        # the rename step with the target missing and a negative hot delta.
        fs, fakeos = _make_filesystem()
        program = [
            ("mk", f"{COLD}/b", SRC_BODY),
            ("mk", f"{HOT}/h", HOT_ONE),
            ("mk", f"{HOT}/t", TARGET_BODY),
            ("mk", f"{HOT}/fill", FILL_BODY),
            ("open_ro", f"{COLD}/b", "srcfd"),
            ("open_ro", f"{HOT}/t", "tgtfd"),
            ("read_check", "tgtfd"),
            ("rename", f"{COLD}/b", f"{HOT}/t"),
            ("read_check", "srcfd"),
            ("read_check", "tgtfd"),
        ]
        run_program(fs, fakeos, program)
