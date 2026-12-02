# coding:utf-8
"""Tests for the offline backoff rehearsal / slot planning module."""
import pytest

import backoff
from backoff.rehearsal import (
    Attempt,
    Conflict,
    Job,
    ScriptedCall,
    ScriptedInterface,
    VirtualClock,
    find_conflicts,
    plan_batch,
    rehearse,
    replay_job,
)


def predicate_retry_job(job_id="A", device_id="dev1", start=0,
                        second_value=True, max_time=5, interval=3,
                        wait_class="w"):
    calls = [
        ScriptedCall(4, value=False),
        ScriptedCall(1, value=second_value),
    ]
    return Job(
        job_id=job_id, device_id=device_id, start=start,
        interface=ScriptedInterface(calls),
        mode="predicate", wait_gen=backoff.constant,
        max_time=max_time, jitter=None, wait_class=wait_class,
        wait_gen_kwargs={"interval": interval},
    )


def single_success_job(job_id, device_id, start, duration=2):
    return Job(
        job_id=job_id, device_id=device_id, start=start,
        interface=ScriptedInterface([ScriptedCall(duration, value=True)]),
        mode="predicate", wait_gen=backoff.constant,
        jitter=None, wait_gen_kwargs={"interval": 3},
    )


def test_virtual_clock_only_moves_when_advanced():
    vclock = VirtualClock()
    assert vclock.now == 0.0
    vclock.advance(2.5)
    assert vclock.now == 2.5
    with pytest.raises(ValueError):
        vclock.advance(-1)


def test_replay_matches_library_timing_without_real_sleep(monkeypatch):
    # The rehearsal must never call time.sleep: all timing is virtual.
    def no_sleep(_seconds):
        raise AssertionError("rehearsal must not really sleep")

    monkeypatch.setattr("time.sleep", no_sleep)

    result = replay_job(predicate_retry_job(), {})

    assert result.outcome == "success"
    assert result.start == 0
    assert result.end == 8
    assert [(a.tries, a.start, a.end, a.outcome) for a in result.attempts] == [
        (1, 0, 4, "retry"),
        (2, 7, 8, "success"),
    ]
    # First backoff keeps the library's 3s wait because elapsed at the
    # start of attempt one is 0 and max_time is 5 (nothing to clamp yet).
    assert result.original_waits == (3,)
    assert result.waits == (3,)


def test_repeated_replay_keeps_registered_start():
    job = predicate_retry_job()
    first = replay_job(job, {3: 1})
    second = replay_job(job, {3: 1})
    assert first.attempts[0].start == second.attempts[0].start == 0
    assert first.running_intervals == second.running_intervals
    # The interface re-arms itself, so both replays consume the full script.
    assert len(job.interface.calls) == 2


def test_max_time_clamp_uses_library_next_wait():
    # Elapsed is measured at each attempt start, so the first wait is never
    # clamped. On the second backoff the elapsed budget is 4s of the 5s
    # max_time, so the 3s wait is clamped to the 1s that remains.
    job = Job(
        job_id="C", device_id="dev1", start=0,
        interface=ScriptedInterface([
            ScriptedCall(1, value=False),
            ScriptedCall(1, value=False),
            ScriptedCall(1, value=True),
        ]),
        mode="predicate", wait_gen=backoff.constant,
        max_time=5, jitter=None, wait_gen_kwargs={"interval": 3},
    )
    result = replay_job(job, {})
    assert result.outcome == "success"
    assert result.original_waits == (3, 1)
    assert [a.start for a in result.attempts] == [0, 4, 6]


def test_jitter_is_applied_before_table_mapping():
    job = Job(
        job_id="J", device_id="dev1", start=0,
        interface=ScriptedInterface([
            ScriptedCall(1, value=False),
            ScriptedCall(1, value=True),
        ]),
        mode="predicate", wait_gen=backoff.constant,
        jitter=lambda value: value + 1,
        wait_gen_kwargs={"interval": 3},
    )
    result = replay_job(job, {})
    # Generator value 3 -> jitter makes the effective original wait 4.
    assert result.original_waits == (4,)
    assert result.attempts[1].start == 1 + 4


def test_identity_table_conflicts_on_shared_device_slot():
    report = rehearse([
        predicate_retry_job(),
        single_success_job("B", "dev1", start=6),
    ])
    assert report.success is False
    assert len(report.conflicts) == 1
    conflict = report.conflicts[0]
    assert conflict == Conflict(
        device_id="dev1", job_id="A", other_job_id="B",
        interval=(7, 8), other_interval=(6, 8), overlap=(7, 8),
    )


def test_half_open_intervals_touching_at_endpoint_do_not_conflict():
    # Remapped A runs [5, 6); B exclusively owns [6, 8). Touching at 6 is fine.
    plan = plan_batch(
        [predicate_retry_job(), single_success_job("B", "dev1", start=6)],
        wait_tables=[{3: 1}],
    )
    assert plan is not None
    assert plan.success is True
    assert plan.conflicts == ()
    result_a = next(r for r in plan.results if r.job_id == "A")
    assert result_a.running_intervals == ((0, 4), (5, 6))
    assert result_a.waits == (1,)


def test_independent_devices_never_conflict_or_expand_intervals():
    # Identical schedules on separate devices must not generate any record.
    jobs = [
        single_success_job("X", "device-a", start=6),
        single_success_job("Y", "device-b", start=6),
        single_success_job("Z", "device-b", start=6),
    ]
    report = rehearse(jobs)
    same_device = find_conflicts(report.results)
    assert len(same_device) == 1
    assert {(c.job_id, c.other_job_id) for c in same_device} == {("Y", "Z")}
    # X shares the exact interval but lives on another device: no conflict.
    assert all("X" not in (c.job_id, c.other_job_id) for c in same_device)


def test_plan_prefers_identity_and_minimizes_changed_entries():
    jobs = [
        predicate_retry_job(),
        single_success_job("B", "dev1", start=6),
    ]
    # Identity already conflicts, so a feasible table needs the 3 -> 1 entry.
    plan = plan_batch(jobs, wait_tables=[{3: 2}, {3: 1}])
    assert plan is not None
    assert plan.change_count == 1
    assert plan.changed == {("w", 3): (3, 1)}


def test_plan_returns_none_when_no_table_delivers_batch():
    # A table that only shortens to 2s still lands A's second run on [6, 7).
    plan = plan_batch(
        [predicate_retry_job(), single_success_job("B", "dev1", start=6)],
        wait_tables=[{3: 2}],
    )
    assert plan is None


def test_plan_counts_one_change_per_shared_wait_class_entry():
    jobs = [
        predicate_retry_job(job_id="A1"),
        predicate_retry_job(job_id="A2", start=10),
        single_success_job("B", "dev1", start=6),
    ]
    plan = plan_batch(jobs, wait_tables=[{3: 1}])
    assert plan is not None
    # Both A jobs share wait class "w" and original value 3: a single table
    # entry changes them both, counted once.
    assert plan.change_count == 1
    for result in plan.results:
        if result.job_id in ("A1", "A2"):
            assert result.waits == (1,)


def test_scoped_wait_class_entry_does_not_touch_other_classes():
    other = predicate_retry_job(job_id="A2", wait_class="other")
    plan = plan_batch([other], wait_tables=[{("w", 3): 1}])
    # The scoped entry targets class "w"; class "other" keeps its 3s wait.
    assert plan is not None
    assert plan.results[0].waits == (3,)
    assert plan.change_count == 0


def test_scoped_entry_takes_precedence_over_global_entry():
    job = predicate_retry_job()
    result = replay_job(job, {3: 9, ("w", 3): 1})
    assert result.waits == (1,)


def test_second_attempt_at_deadline_can_start_but_cannot_schedule_third():
    # Second attempt still asks to retry. It starts at t5 (elapsed 5 ==
    # max_time), so a third attempt is forbidden and the job gives up.
    job = predicate_retry_job(second_value=False)
    result = replay_job(job, {3: 1})
    assert result.outcome == "giveup"
    assert [(a.tries, a.start, a.end, a.outcome) for a in result.attempts] == [
        (1, 0, 4, "retry"),
        (2, 5, 6, "giveup"),
    ]
    assert result.waits == (1,)


def test_max_tries_giveup_for_predicate():
    job = Job(
        job_id="M", device_id="dev1", start=0,
        interface=ScriptedInterface([ScriptedCall(1, value=False)
                                     for _ in range(5)]),
        mode="predicate", wait_gen=backoff.constant,
        max_tries=3, jitter=None, wait_gen_kwargs={"interval": 0},
    )
    result = replay_job(job, {})
    assert result.outcome == "giveup"
    assert len(result.attempts) == 3
    assert result.attempts[-1].outcome == "giveup"


def test_predicate_wait_generator_exhaustion_records_giveup():
    # An empty constant schedule terminates the wait generator immediately, so
    # the first retryable return cannot even obtain a wait and gives up.
    job = Job(
        job_id="P", device_id="dev1", start=0,
        interface=ScriptedInterface([ScriptedCall(1, value=False)]),
        mode="predicate", wait_gen=backoff.constant,
        jitter=None, wait_gen_kwargs={"interval": ()},
    )
    result = replay_job(job, {})
    assert result.outcome == "giveup"
    assert len(result.attempts) == 1
    assert result.attempts[0].outcome == "giveup"
    assert result.waits == ()


def test_exception_max_tries_giveup():
    job = Job(
        job_id="T", device_id="dev3", start=0,
        interface=ScriptedInterface([ScriptedCall(1, exception=KeyError())
                                     for _ in range(4)]),
        mode="exception", wait_gen=backoff.constant,
        exception=KeyError, max_tries=2, jitter=None,
        wait_gen_kwargs={"interval": 0},
    )
    result = replay_job(job, {})
    assert result.outcome == "giveup"
    assert len(result.attempts) == 2
    assert isinstance(result.exception, KeyError)


def test_exception_wait_generator_exhaustion_records_termination():
    # A one-element wait generator can only back off once; the second failure
    # exhausts it and on_exception records a giveup carrying the exception.
    job = Job(
        job_id="D", device_id="dev3", start=0,
        interface=ScriptedInterface([
            ScriptedCall(1, exception=KeyError("boom")),
            ScriptedCall(1, exception=KeyError("boom")),
        ]),
        mode="exception", wait_gen=backoff.constant,
        exception=KeyError, jitter=None,
        wait_gen_kwargs={"interval": (3,)},
    )
    result = replay_job(job, {})
    assert result.outcome == "giveup"
    assert isinstance(result.exception, KeyError)
    assert result.raise_on_giveup is True
    assert [(a.tries, a.outcome) for a in result.attempts] == [
        (1, "retry"), (2, "giveup"),
    ]
    assert result.running_intervals == ((0, 1), (4, 5))


def test_exception_giveup_predicate_terminates_immediately():
    def giveup(_error):
        return True

    job = Job(
        job_id="G", device_id="dev3", start=0,
        interface=ScriptedInterface([
            ScriptedCall(1, exception=ValueError("fatal")),
        ]),
        mode="exception", wait_gen=backoff.constant,
        exception=ValueError, giveup=giveup, jitter=None,
        wait_gen_kwargs={"interval": 3},
    )
    result = replay_job(job, {})
    assert result.outcome == "giveup"
    assert len(result.attempts) == 1
    assert isinstance(result.exception, ValueError)
    assert result.waits == ()


def test_exception_success_path():
    job = Job(
        job_id="E", device_id="dev3", start=0,
        interface=ScriptedInterface([
            ScriptedCall(1, exception=KeyError()),
            ScriptedCall(1, value="ok"),
        ]),
        mode="exception", wait_gen=backoff.constant,
        exception=KeyError, jitter=None, wait_gen_kwargs={"interval": 2},
    )
    result = replay_job(job, {})
    assert result.outcome == "success"
    assert result.value == "ok"
    assert result.running_intervals == ((0, 1), (3, 4))


def test_rehearse_reports_giveup_and_conflicts_together():
    failing = predicate_retry_job(job_id="A", second_value=False)
    report = rehearse([failing, single_success_job("B", "dev1", start=6)],
                      table={3: 1})
    assert report.success is False
    assert report.results[0].outcome == "giveup"
    # Given up at [5, 6) and B running [6, 8) do not overlap.
    assert report.conflicts == ()


def test_attempt_and_result_carry_requested_detail():
    result = replay_job(predicate_retry_job(), {})
    attempt = result.attempts[0]
    assert isinstance(attempt, Attempt)
    assert attempt.duration == 4
    assert attempt.value is False
    assert attempt.original_wait == 3 and attempt.wait == 3
    assert result.running_intervals == ((0, 4), (7, 8))


def test_scripted_interface_requires_at_least_one_call():
    with pytest.raises(ValueError):
        ScriptedInterface([])


def test_scripted_interface_stops_when_script_is_exhausted():
    interface = ScriptedInterface([ScriptedCall(1, value=True)])
    assert interface() is True
    with pytest.raises(StopIteration):
        interface()
    # reset() re-arms the original script for another replay.
    interface.reset()
    assert interface() is True


def test_plan_uses_identity_table_when_batch_already_fits():
    jobs = [
        single_success_job("A", "dev1", start=0),
        single_success_job("B", "dev2", start=6),
    ]
    plan = plan_batch(jobs, wait_tables=[{3: 1}])
    assert plan is not None
    assert plan.change_count == 0
    assert plan.changed == {}


def test_plan_tie_keeps_earlier_table():
    jobs = [
        predicate_retry_job(),
        single_success_job("B", "dev1", start=6),
    ]
    # Both entries resolve the conflict with a single changed wait value.
    plan = plan_batch(jobs, wait_tables=[{3: 1}, {3: 0}])
    assert plan is not None
    assert plan.change_count == 1
    assert plan.changed == {("w", 3): (3, 1)}
    assert plan.table == {3: 1}


def test_invalid_job_mode_and_missing_exception_type():
    interface = ScriptedInterface([ScriptedCall(1, value=True)])
    with pytest.raises(ValueError):
        Job(job_id="X", device_id="d", start=0, interface=interface,
            mode="bogus", wait_gen=backoff.constant)
    with pytest.raises(ValueError):
        Job(job_id="X", device_id="d", start=0, interface=interface,
            mode="exception", wait_gen=backoff.constant)
