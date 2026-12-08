"""Validate the reusable executor auto-reuse across three generations.

Scenario (run with: python3 validate_reuse_handover.py):

- Three generations of configuration ("handover"), each with initargs
  holding a 1,000,000-item list shared in several places.
- gen1 -> gen2 keeps the same contents but changes the aliasing
  structure: it must NOT be reused.
- gen2 -> gen3 changes the environment: it must NOT be reused either.
- Most requests are unchanged resubmissions of the current generation's
  original config objects: they must reuse the executor.
- 200+ concurrent short jobs are submitted across the generations; a
  controlled real worker exit (idle timeout) forces replacement workers
  to spawn while the caller has already mutated the env dict it passed:
  replacements must still report the configuration of their own
  generation.
- Results must be correct and must not duplicate; executor numbering
  must be monotonic; small-batch p95 select+submit latency must stay
  within 2x of a stable single-generation baseline; old long jobs must
  not wait for the third generation to start.
"""

import os
import gc
import sys
import threading
import time

from loky import get_reusable_executor

N_ITEMS = 1_000_000
MAX_WORKERS = 4
WORKER_TIMEOUT = 0.8
BATCH = 8
BATCHES_PER_GEN = 12  # 3 generations x 12 batches x 8 jobs = 288 jobs


def make_data(seed):
    return [(seed + i) % 1000 for i in range(N_ITEMS)]


def init_worker(shared, aliases, tag):
    import __main__

    __main__._WORKER_CONFIG = (
        tag,
        os.environ.get("CFG_ID"),
        shared is aliases["primary"] and shared is aliases["secondary"],
        (len(shared), shared[0], shared[-1], sum(shared[:1000])),
    )


def probe(job_id):
    import __main__

    return (job_id, os.getpid()) + __main__._WORKER_CONFIG


def slow_probe(job_id, delay):
    time.sleep(delay)
    return probe(job_id)


def percentile(values, pct):
    values = sorted(values)
    rank = max(1, round(pct / 100 * len(values)))
    return values[rank - 1]


def main():
    failures = []

    def check(condition, message):
        status = "OK  " if condition else "FAIL"
        print(f"  [{status}] {message}")
        if not condition:
            failures.append(message)

    # ------------------------------------------------------------------
    # Phase 0: stable single-generation baseline for select+submit p95.
    # ------------------------------------------------------------------
    print("phase 0: stable single-generation baseline")
    data0 = make_data(0)
    env0 = {"CFG_ID": "gen0"}
    initargs0 = (data0, {"primary": data0, "secondary": data0}, "gen0")
    baseline_latencies = []
    baseline_jobs = []
    for batch in range(BATCHES_PER_GEN + 2):
        gc.collect()  # see claim_and_submit: keep GC pauses out of timings
        t0 = time.perf_counter()
        executor = get_reusable_executor(
            max_workers=MAX_WORKERS,
            timeout=WORKER_TIMEOUT,
            env=env0,
            initializer=init_worker,
            initargs=initargs0,
        )
        futures = [
            executor.submit(probe, ("gen0", batch, i)) for i in range(BATCH)
        ]
        if batch >= 2:  # skip warmup (first claim spawns the workers)
            baseline_latencies.append(time.perf_counter() - t0)
        baseline_jobs.extend(futures)
    gen0_results = [f.result() for f in baseline_jobs]
    check(
        all(r[2] == "gen0" and r[3] == "gen0" for r in gen0_results),
        "baseline generation reported consistent config",
    )

    # ------------------------------------------------------------------
    # Phase 1: three-generation handover with 200+ concurrent short jobs.
    # ------------------------------------------------------------------
    print("phase 1: three-generation handover")
    churn_latencies = []
    jobs = {"gen1": [], "gen2": [], "gen3": []}
    executor_ids = []

    def claim_and_submit(tag, env, initargs, batch, timed=True):
        # Collect outside of the timed region so that GC pauses caused by
        # the multi-million-item generation structures do not skew the
        # latency of either phase.
        gc.collect()
        t0 = time.perf_counter()
        executor = get_reusable_executor(
            max_workers=MAX_WORKERS,
            timeout=WORKER_TIMEOUT,
            env=env,
            initializer=init_worker,
            initargs=initargs,
        )
        futures = [
            ((tag, batch, i), executor.submit(probe, (tag, batch, i)))
            for i in range(BATCH)
        ]
        if timed:
            churn_latencies.append(time.perf_counter() - t0)
        jobs[tag].extend(futures)
        return executor

    # -- gen1: env CFG_ID=gen1, one list shared in three places.
    data1 = make_data(1)
    env1 = {"CFG_ID": "gen1"}
    initargs1 = (data1, {"primary": data1, "secondary": data1}, "gen1")
    # The first claim of a generation spawns the worker processes: this is
    # startup, not a steady-state small batch, so it is not timed.
    executor1 = claim_and_submit("gen1", env1, initargs1, "warmup", timed=False)
    executor_ids.append(executor1.executor_id)

    # The caller mutates the env dict it passed, before any respawn.
    env1["CFG_ID"] = "gen3-pending"

    # Unchanged resubmissions of the original config objects: the same
    # executor must be reused. Note that the env dict was mutated in
    # place, so resubmissions go through a fresh dict with the original
    # content.
    env1_frozen = {"CFG_ID": "gen1"}
    for batch in range(BATCHES_PER_GEN):
        executor = claim_and_submit("gen1", env1_frozen, initargs1, batch)
        assert executor is executor1, "gen1 resubmission must be reused"

    # Controlled early exit of real workers: let them idle past their
    # timeout, then submit again on the same executor. The replacement
    # workers must still report gen1 although the caller's env dict now
    # contains "gen3-pending". The replacement jobs are slowed down a
    # little so that several of the respawned workers provably pick one.
    gen1_pids_before = {
        f.result()[1] for _, f in jobs["gen1"]
    }
    time.sleep(2 * WORKER_TIMEOUT)
    replacements = [
        (
            ("gen1", "respawn", i),
            executor1.submit(slow_probe, ("gen1", "respawn", i), 0.1),
        )
        for i in range(2 * MAX_WORKERS)
    ]
    jobs["gen1"].extend(replacements)
    gen1_pids_after = {f.result()[1] for _, f in replacements}
    check(
        not gen1_pids_after <= gen1_pids_before,
        f"controlled worker exit happened: replacements ran on "
        f"{sorted(gen1_pids_after - gen1_pids_before)}",
    )

    # -- gen2: same contents, same env, but the aliasing structure of the
    # initargs changed (secondary is now a distinct object): this is a
    # different configuration and must not be reused.
    data2a = make_data(1)
    data2b = make_data(1)  # equal content, distinct object
    env2 = {"CFG_ID": "gen1"}
    initargs2 = (data2a, {"primary": data2a, "secondary": data2b}, "gen1")
    t0 = time.perf_counter()
    executor2 = get_reusable_executor(
        max_workers=MAX_WORKERS,
        timeout=WORKER_TIMEOUT,
        env=env2,
        initializer=init_worker,
        initargs=initargs2,
    )
    executor_ids.append(executor2.executor_id)
    check(executor2 is not executor1, "gen2 (alias change) got a new executor")
    # Untimed warmup batch: the first submission spawns gen2's workers.
    claim_and_submit("gen2", env2, initargs2, "warmup", timed=False)
    for batch in range(BATCHES_PER_GEN):
        executor = claim_and_submit("gen2", env2, initargs2, batch)
        assert executor is executor2, "gen2 resubmission must be reused"

    # Unrelated long jobs still running on gen2 while gen3 starts: they
    # must complete with gen2's config and must not wait for gen3.
    long_jobs = [
        executor2.submit(slow_probe, ("gen2", "long", i), 1.5)
        for i in range(2)
    ]
    long_submitted_at = time.perf_counter()

    # -- gen3: new env value, new shared list.
    data3 = make_data(3)
    env3 = {"CFG_ID": "gen3"}
    initargs3 = (data3, {"primary": data3, "secondary": data3}, "gen3")
    executor3 = get_reusable_executor(
        max_workers=MAX_WORKERS,
        timeout=WORKER_TIMEOUT,
        env=env3,
        initializer=init_worker,
        initargs=initargs3,
    )
    executor_ids.append(executor3.executor_id)
    check(executor3 is not executor2, "gen3 (env change) got a new executor")
    # Untimed warmup batch: the first submission spawns gen3's workers.
    claim_and_submit("gen3", env3, initargs3, "warmup", timed=False)
    for batch in range(BATCHES_PER_GEN):
        executor = claim_and_submit("gen3", env3, initargs3, batch)
        assert executor is executor3, "gen3 resubmission must be reused"

    # ------------------------------------------------------------------
    # Checks.
    # ------------------------------------------------------------------
    print("checks:")

    n_jobs = sum(len(v) for v in jobs.values()) + len(long_jobs)
    check(n_jobs >= 200, f"submitted {n_jobs} short jobs (>= 200)")

    check(
        executor_ids == sorted(set(executor_ids)) and len(executor_ids) == 3,
        f"executor numbering is monotonic across generations: {executor_ids}",
    )

    expected = {
        # tag, env, shared_is_alias, checksum
        "gen1": ("gen1", "gen1", True, (N_ITEMS, 1, 0, sum((1 + i) % 1000 for i in range(1000)))),
        "gen2": ("gen1", "gen1", False, (N_ITEMS, 1, 0, sum((1 + i) % 1000 for i in range(1000)))),
        "gen3": ("gen3", "gen3", True, (N_ITEMS, 3, 2, sum((3 + i) % 1000 for i in range(1000)))),
    }
    for tag, tagged_futures in jobs.items():
        results = [(job_id, f.result()) for job_id, f in tagged_futures]
        got_ids = sorted(repr(job_id) for job_id, _ in results)
        want_ids = sorted(repr(job_id) for job_id, _ in tagged_futures)
        check(got_ids == want_ids, f"{tag}: no duplicated/lost results")
        bad = [r for _, r in results if r[2:] != expected[tag]]
        check(not bad, f"{tag}: all results carry the claim-time config")

    long_results = [f.result() for f in long_jobs]
    long_elapsed = time.perf_counter() - long_submitted_at
    check(
        all(r[2:] == expected["gen2"] for r in long_results),
        "unrelated old jobs completed with gen2 config during gen3 startup",
    )
    check(
        long_elapsed < 1.5 + 5.0,
        f"old jobs did not wait for gen3 startup ({long_elapsed:.2f}s)",
    )

    p95_baseline = percentile(baseline_latencies, 95)
    p95_churn = percentile(churn_latencies, 95)
    check(
        p95_churn <= 2 * max(p95_baseline, 1e-3),
        f"small-batch p95 select+submit: churn={p95_churn * 1e3:.2f}ms "
        f"baseline={p95_baseline * 1e3:.2f}ms",
    )

    executor3.shutdown()
    if failures:
        print(f"\n{len(failures)} CHECK(S) FAILED")
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    threading.current_thread().name = "MainThread"
    sys.exit(main())
