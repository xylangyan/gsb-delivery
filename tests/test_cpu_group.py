#!/usr/bin/env python3

# Copyright (c) 2009, Giampaolo Rodola'. All rights reserved.
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Tests for the group process CPU sampling APIs.

The process reads use frozen counter doubles, so no real process or
real system CPU counter is needed and any PID reuse / generation
change can be reproduced exactly.
"""

import threading
from unittest import mock

import psutil
import psutil._ntuples as ntuples

from . import PsutilTestCase
from . import pytest


def make_cpu_times(user, system=0.0):
    fields = ntuples.pcputimes._fields
    values = {
        "user": user,
        "system": system,
        "children_user": 0.0,
        "children_system": 0.0,
    }
    if "iowait" in fields:
        values["iowait"] = 0.0
    return ntuples.pcputimes(**values)


def pid_exists_side_effect(pid):
    raise psutil.NoSuchProcess(pid)


class FakeProcess:
    """A frozen stand-in for Process, so no real process is sampled."""

    def __init__(self, pid, create_time=100.0, cpu=(1.0, 1.0), gone=False):
        self.pid = pid
        self._create_time = create_time
        self._cpu = cpu
        self._gone = gone
        self.calls = []

    def oneshot(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def _read(self, name):
        self.calls.append(name)
        if self._gone:
            raise psutil.NoSuchProcess(self.pid)

    def create_time(self):
        self._read("create_time")
        return self._create_time

    def cpu_times(self):
        self._read("cpu_times")
        return make_cpu_times(*self._cpu)


class GoneProcess(FakeProcess):
    """A process that always raises NoSuchProcess."""

    def __init__(self, pid):
        super().__init__(pid, gone=True)


class GonePid12(FakeProcess):
    """A process which is gone only when PID is 12."""

    def __init__(self, pid):
        super().__init__(pid, gone=pid == 12)


class TestProcessCpuSnapshot(PsutilTestCase):
    def test_reads_group_at_one_time(self):
        fake = mock.Mock(side_effect=FakeProcess)
        before = dict(psutil._last_cpu_times_2)
        with mock.patch.object(psutil, "Process", fake):
            snap = psutil.process_cpu_snapshot([1, 2, 1])
        assert set(snap.samples) == {1, 2}
        assert len(snap) == 2
        assert snap.requested == (1, 2)
        assert snap.complete
        assert fake.call_args_list[0] == mock.call(1)
        # every item shares the same actual sampling time
        assert snap[1].sampled_at == snap[2].sampled_at == snap.sampled_at
        # no per-process cpu_percent state is touched or cached
        assert psutil._last_cpu_times_2 == before

    def test_pid_generation_evidence(self):
        with mock.patch.object(psutil, "Process", FakeProcess):
            snap = psutil.process_cpu_snapshot([3])
        sample = snap[3]
        assert sample.create_time == 100.0
        assert sample.cpu_seconds == 2.0

    def test_missing_process_is_recorded(self):
        with mock.patch.object(psutil, "Process", GoneProcess):
            snap = psutil.process_cpu_snapshot([4, 5])
        assert snap.samples == {}
        assert set(snap.errors) == {4, 5}
        assert not snap.complete
        assert snap.missing == (4, 5)
        assert isinstance(snap.error(4), psutil.NoSuchProcess)
        assert snap.get(6) is None

    def test_real_process_object(self):
        p = psutil.Process()
        with p.oneshot():
            assert p.create_time() > 0
        snap = psutil.process_cpu_snapshot([p])
        assert p.pid in snap
        cpu = snap[p.pid].cpu_times
        assert snap[p.pid].cpu_seconds == cpu.user + cpu.system

    def test_double_without_oneshot(self):
        class Bare:
            def __init__(self, pid):
                self.pid = pid

            def create_time(self):
                return 100.0

            def cpu_times(self):
                return make_cpu_times(1.0, 1.0)

        with mock.patch.object(psutil, "Process", Bare):
            snap = psutil.process_cpu_snapshot([6])
        assert snap[6].cpu_seconds == 2.0

    def test_invalid_arguments(self):
        with pytest.raises(TypeError):
            psutil.process_cpu_snapshot(1)
        with pytest.raises(TypeError):
            psutil.process_cpu_snapshot(["x"])
        with pytest.raises(TypeError):
            psutil.process_cpu_snapshot([True])
        with pytest.raises(ValueError):
            psutil.process_cpu_snapshot([-1])


class TestProcessCpuReport(PsutilTestCase):
    def make_snapshot(self, sampled_at, procs):
        """Build a snapshot at an exact sampling moment from a
        {pid: FakeProcess} mapping.
        """
        factory = mock.Mock(side_effect=lambda pid: procs[pid])

        def clock():
            return sampled_at

        with mock.patch.object(psutil, "_cpu_sample_clock", clock):
            with mock.patch.object(psutil, "Process", factory):
                return psutil.process_cpu_snapshot(list(procs))

    def test_fast_and_slow_reports_keep_own_windows(self):
        slow = psutil.ProcessCpuReport()
        fast = psutil.ProcessCpuReport()

        # slow window start: 1.0s, X and Y original generation
        x1 = FakeProcess(1001, create_time=10.0, cpu=(1.0, 0.0))
        y1 = FakeProcess(1002, create_time=20.0, cpu=(2.0, 0.0))
        start = self.make_snapshot(1.0, {1001: x1, 1002: y1})
        assert slow.commit(start).reason == "baseline"

        # fast report reads two items at 2.0s; independent baseline
        f1 = FakeProcess(2001, cpu=(1.0, 1.0))
        f2 = FakeProcess(2002, cpu=(1.0, 1.0))
        fast_start = self.make_snapshot(0.0, {2001: f1, 2002: f2})
        fast.commit(fast_start)
        fast_end = self.make_snapshot(2.0, {2001: f1, 2002: f2})
        fast_result = fast.commit(fast_end)
        assert fast_result.reason == "window"
        assert fast.version == 2
        assert slow.version == 1

        # slow window end at 4.0s: X has a new generation (same PID,
        # different create_time), Y's original generation has 1.2s more
        x2 = FakeProcess(1001, create_time=11.0, cpu=(5.0, 0.0))
        y2 = FakeProcess(1002, create_time=20.0, cpu=(3.2, 0.0))
        end = self.make_snapshot(4.0, {1001: x2, 1002: y2})
        result = slow.commit(end)

        assert result.window_start == 1.0
        assert result.window_end == 4.0
        assert result.duration == 3.0
        xitem = result.items[1001]
        yitem = result.items[1002]
        assert xitem.status == "new_generation"
        assert xitem.start_create_time == 10.0
        assert xitem.end_create_time == 11.0
        assert xitem.cpu_seconds is None
        assert not xitem.verifiable
        # Y: 1.2 raw CPU seconds over 3 actual seconds = 40%
        assert yitem.status == "ok"
        assert yitem.start_cpu_seconds == pytest.approx(2.0)
        assert yitem.end_cpu_seconds == pytest.approx(3.2)
        assert yitem.cpu_seconds == pytest.approx(1.2)
        assert yitem.percent == pytest.approx(40.0)
        assert yitem.start_time == 1.0
        assert yitem.end_time == 4.0
        # X is excluded from the auditable total
        assert result.total_seconds == pytest.approx(1.2)
        assert result.total_percent == pytest.approx(40.0)
        assert [x.pid for x in result.categories["new_generation"]] == [1001]

    def test_require_all_rejection_keeps_last_confirmed_group(self):
        slow = psutil.ProcessCpuReport()
        fast = psutil.ProcessCpuReport()
        y1 = FakeProcess(1002, create_time=20.0, cpu=(2.0, 0.0))
        z1 = FakeProcess(1003, create_time=30.0, cpu=(1.0, 0.0))
        start = self.make_snapshot(1.0, {1002: y1, 1003: z1})
        slow.commit(start)

        # Y advances, but Z disappears at the window end
        y2 = FakeProcess(1002, create_time=20.0, cpu=(3.2, 0.0))
        z2 = FakeProcess(1003, gone=True)
        end = self.make_snapshot(4.0, {1002: y2, 1003: z2})
        assert end.missing == (1003,)
        rejected = slow.commit(end, require_all=True)
        assert rejected.rejected
        assert not rejected.committed
        assert rejected.items[1002].status == "ok"
        assert rejected.items[1003].status == "missing_end"
        # not even the fully verifiable Y baseline was advanced
        assert slow.baseline is start
        assert slow.version == 1

        # a fast report succeeds in between; it must not touch slow
        f1 = FakeProcess(2001, cpu=(1.0, 1.0))
        fast.commit(self.make_snapshot(0.0, {2001: f1}))
        fast.commit(self.make_snapshot(2.0, {2001: f1}))
        assert fast.version == 2
        assert slow.baseline is start

        # the next slow window still starts from the last confirmed
        # whole-group snapshot (the 1.0s one), not from the rejected end
        y3 = FakeProcess(1002, create_time=20.0, cpu=(5.0, 0.0))
        z3 = FakeProcess(1003, create_time=30.0, cpu=(2.0, 0.0))
        next_end = self.make_snapshot(4.5, {1002: y3, 1003: z3})
        result = slow.commit(next_end)
        assert result.window_start == 1.0
        assert result.window_end == 4.5
        assert result.items[1002].status == "ok"
        assert result.items[1003].status == "ok"

    def test_first_sample_is_baseline(self):
        report = psutil.ProcessCpuReport()
        with mock.patch.object(psutil, "Process", FakeProcess):
            result = report.sample([1])
        assert result.committed
        assert result.reason == "baseline"
        assert result.items == {}
        assert report.baseline is result.end_snapshot
        assert report.version == 1

    def test_window_raw_seconds_and_percent(self):
        report = psutil.ProcessCpuReport()
        with mock.patch.object(psutil, "Process", FakeProcess):
            report.sample([1])
        with mock.patch.object(psutil, "Process", FakeProcess):
            result = report.sample([1])
        # both reads return the same frozen counter: zero delta
        assert result.reason == "window"
        assert result.total_seconds == 0.0
        assert result.total_percent == 0.0

    def test_window_percent_uses_sampling_times(self):
        class Advancing(FakeProcess):
            def __init__(self, pid):
                super().__init__(pid, cpu=(1.2, 0.0))

        clock = mock.Mock(side_effect=[10.0, 14.0])
        report = psutil.ProcessCpuReport()
        with mock.patch.object(psutil, "_cpu_sample_clock", clock):
            with mock.patch.object(psutil, "Process", FakeProcess):
                report.sample([1])
            with mock.patch.object(psutil, "Process", Advancing):
                result = report.sample([1])
        item = result.items[1]
        # window elapsed is 4 actual seconds
        assert result.window_start == 10.0
        assert result.window_end == 14.0
        assert result.duration == 4.0
        # Y's real generation consumed 1.2 seconds of CPU
        assert item.start_cpu_seconds == pytest.approx(2.0)
        assert item.end_cpu_seconds == pytest.approx(1.2)
        # it went backwards, so it is not verifiable
        assert item.status == "counter_regression"

    def test_reports_are_independent(self):
        fast = psutil.ProcessCpuReport()
        slow = psutil.ProcessCpuReport()
        with mock.patch.object(psutil, "Process", FakeProcess):
            fast.sample([1])
            slow.sample([1])
            assert fast.version == 1
            assert slow.version == 1
            fast.sample([1])
        assert fast.version == 2
        assert slow.version == 1
        # the fast commit did not move the slow baseline
        assert slow.baseline is slow.last_result.end_snapshot

    def test_require_all_rejects_whole_group(self):
        report = psutil.ProcessCpuReport()
        with mock.patch.object(psutil, "Process", FakeProcess):
            report.sample([10, 11, 12])

        baseline = report.baseline
        with mock.patch.object(psutil, "Process", GonePid12):
            result = report.sample([10, 11, 12], require_all=True)
        assert result.rejected
        assert not result.committed
        assert [x.pid for x in result.categories["missing_end"]] == [12]
        # nothing was advanced for any item
        assert report.baseline is baseline
        assert report.version == 1

        # a later non-required commit still reports and advances
        with mock.patch.object(psutil, "Process", GonePid12):
            result = report.sample([10, 11, 12])
        assert result.committed
        assert result.reason == "window"
        assert {x.pid for x in result.verifiable} == {10, 11}
        assert result.total_seconds == 0.0

    def test_new_generation_not_counted(self):
        class ReusedPid(FakeProcess):
            def __init__(self, pid):
                super().__init__(pid)
                if pid == 20:
                    self._create_time = 200.0
                    self._cpu = (5.0, 0.0)

        report = psutil.ProcessCpuReport()
        with mock.patch.object(psutil, "Process", FakeProcess):
            report.sample([20, 21])
        with mock.patch.object(psutil, "Process", ReusedPid):
            result = report.sample([20, 21])
        item = result.items[20]
        assert item.status == "new_generation"
        assert item.start_create_time == 100.0
        assert item.end_create_time == 200.0
        assert not item.verifiable
        assert 20 not in {x.pid for x in result.verifiable}
        # 21 is still counted
        assert {x.pid for x in result.verifiable} == {21}
        assert result.total_seconds == 0.0

    def test_counter_regression_listed(self):
        class Regressed(FakeProcess):
            def __init__(self, pid):
                super().__init__(pid, cpu=(0.1, 0.1))

        report = psutil.ProcessCpuReport()
        with mock.patch.object(psutil, "Process", FakeProcess):
            report.sample([30])
        with mock.patch.object(psutil, "Process", Regressed):
            result = report.sample([30])
        assert result.items[30].status == "counter_regression"
        assert not result.items[30].verifiable
        assert result.total_seconds == 0.0

    def test_identity_unknown_not_counted(self):
        class Unknown(FakeProcess):
            def __init__(self, pid):
                super().__init__(pid)
                self._create_time = None

        report = psutil.ProcessCpuReport()
        with mock.patch.object(psutil, "Process", FakeProcess):
            report.sample([40])
        with mock.patch.object(psutil, "Process", Unknown):
            result = report.sample([40])
        assert result.items[40].status == "identity_unknown"
        assert result.total_seconds == 0.0

    def test_missing_start_listed(self):
        # the start snapshot lacks PID 12, the end snapshot has it;
        # the other item is still verifiable
        with mock.patch.object(psutil, "Process", GonePid12):
            start = psutil.process_cpu_snapshot([12, 13])
        report = psutil.ProcessCpuReport()
        report.commit(start)
        with mock.patch.object(psutil, "Process", FakeProcess):
            result = report.sample([12, 13])
        assert result.items[12].status == "missing_start"
        assert result.items[13].verifiable
        assert [x.pid for x in result.categories["missing_start"]] == [12]
        assert result.total_seconds == 0.0

    def test_missing_end_listed(self):
        report = psutil.ProcessCpuReport()
        with mock.patch.object(psutil, "Process", FakeProcess):
            report.sample([14])
        with mock.patch.object(psutil, "Process", GoneProcess):
            result = report.sample([14])
        assert result.items[14].status == "missing_end"
        assert result.total_seconds == 0.0

    def test_require_all_success_advances(self):
        report = psutil.ProcessCpuReport()
        with mock.patch.object(psutil, "Process", FakeProcess):
            first = report.sample([60], require_all=True)
            second = report.sample([60], require_all=True)
        assert first.committed and first.reason == "baseline"
        assert second.committed and second.reason == "window"
        assert report.version == 2

    def test_require_all_rejects_first_baseline(self):
        report = psutil.ProcessCpuReport()
        with mock.patch.object(psutil, "Process", GoneProcess):
            result = report.sample([70], require_all=True)
        assert result.rejected
        assert report.baseline is None
        assert report.version == 0

    def test_contended_commit_discards(self):
        report = psutil.ProcessCpuReport()
        with mock.patch.object(psutil, "Process", FakeProcess):
            report.sample([80])
        old_version = report.version
        snapshot = psutil.process_cpu_snapshot([80])
        # commit against the old version, then a stale one is refused
        first = report.commit(snapshot, expected_version=old_version)
        assert first.committed
        second = report.commit(snapshot, expected_version=old_version)
        assert second.contended
        assert not second.committed
        assert report.version == old_version + 1

    def test_threads_advance_old_baseline_once(self):
        report = psutil.ProcessCpuReport()
        with mock.patch.object(psutil, "Process", FakeProcess):
            report.sample([90])

        barrier = threading.Barrier(2)
        results = []

        def commit():
            snapshot = psutil.process_cpu_snapshot([90])
            observed = report.version
            barrier.wait()
            results.append(report.commit(snapshot, expected_version=observed))

        threads = [threading.Thread(target=commit) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # both callers read outside the lock; only one commit wins
        assert report.version == 2
        assert {r.committed for r in results} == {True, False}

    def test_commit_type_check(self):
        report = psutil.ProcessCpuReport()
        with pytest.raises(TypeError):
            report.commit("not a snapshot")


class TestCpuPercentCompatibility(PsutilTestCase):
    def test_plain_process_cpu_percent_still_works(self):
        p = psutil.Process()
        p.cpu_percent(interval=None)
        assert isinstance(p.cpu_percent(interval=0.01), float)
        assert isinstance(psutil.cpu_percent(interval=None), float)
