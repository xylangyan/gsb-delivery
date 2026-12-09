"""Tests for ticket-constrained multi-batch calibration (the awards office).

The tests mirror the formal acceptance rules:

* native per-track log-likelihood values are preserved exactly,
* tracks keep independent initial states and are never concatenated,
* ticket group coverage and simultaneous-use allowances are always enforced,
* ties follow the ledger-registered combination priority,
* acceptance archive tracks are excluded from formal fitting,
* sealed products are order-independent and survive an interrupted reopen,
* reopening with ten times as much unrelated history stays bounded,
* supplementary tickets only reopen related combinations,
* sixty groups with cross-group shared tickets still complete.
"""

import os

import numpy as np
import pytest

from ..standard import KalmanFilter
from ..awards import (
    AllocationEngine,
    CalibrationInput,
    CalibrationLedger,
    CalibrationService,
    DeviceLicense,
    NoFeasibleCombination,
    NoiseLevel,
    Ticket,
    Trajectory,
    TrajectoryScorer,
    calibrate,
    canonical_input_digest,
    configuration_key,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def base_filter():
    return KalmanFilter(
        transition_matrices=0.9,
        transition_covariance=0.1,
        initial_state_mean=0.0,
        initial_state_covariance=1.0,
    )


@pytest.fixture
def levels():
    return [
        NoiseLevel("rare", np.array([[0.01]])),
        NoiseLevel("common", np.array([[0.25]])),
        NoiseLevel("loose", np.array([[1.0]])),
    ]


def make_track(track_id, device_id, group_id, base_filter, seed, length=40,
               selected="common", acceptance=False, initial_mean=None,
               initial_cov=None, gen_filter=None):
    rng = np.random.RandomState(seed)
    generator = gen_filter or base_filter
    _, observations = generator.sample(length, random_state=rng)
    return Trajectory(
        track_id,
        device_id,
        group_id,
        observations,
        selected,
        acceptance=acceptance,
        base_filter=base_filter,
        initial_state_mean=initial_mean,
        initial_state_covariance=initial_cov,
    )


def native_loglikelihood(trajectory, level):
    template = trajectory.base_filter
    params = dict(
        transition_matrices=template.transition_matrices,
        transition_covariance=template.transition_covariance,
        observation_matrices=template.observation_matrices,
        observation_offsets=template.observation_offsets,
        transition_offsets=template.transition_offsets,
        initial_state_mean=(
            trajectory.initial_state_mean
            if trajectory.initial_state_mean is not None
            else template.initial_state_mean
        ),
        initial_state_covariance=(
            trajectory.initial_state_covariance
            if trajectory.initial_state_covariance is not None
            else template.initial_state_covariance
        ),
        observation_covariance=level.observation_covariance,
    )
    return KalmanFilter(**params).loglikelihood(trajectory.raw_observations)


# ---------------------------------------------------------------------------
# Native scoring and independent initial states
# ---------------------------------------------------------------------------
def test_single_track_score_is_native_loglikelihood(base_filter, levels):
    track = make_track("t1", "d1", "g1", base_filter, seed=1, initial_mean=2.0,
                       initial_cov=np.array([[0.5]]))
    scorer = TrajectoryScorer(
        CalibrationInput(levels, [DeviceLicense("d1", "g1", ["common"])], [], [track])
    )
    score = scorer.score(track, "common").loglikelihood
    common = next(lv for lv in levels if lv.name == "common")
    expected = native_loglikelihood(track, common)
    assert np.isclose(score, expected)


def test_tracks_are_never_concatenated(base_filter, levels):
    # Different lengths make any implicit stacking fail; independent initial
    # states further guarantee the tracks cannot share a formal model.
    t1 = make_track("t1", "d1", "g1", base_filter, seed=1, length=25,
                    initial_mean=1.0)
    t2 = make_track("t2", "d2", "g2", base_filter, seed=2, length=37,
                    initial_mean=-3.0)
    raw1, raw2 = t1.raw_observations, t2.raw_observations
    licenses = [
        DeviceLicense("d1", "g1", ["common"]),
        DeviceLicense("d2", "g2", ["common"]),
    ]
    tickets = [Ticket("T", ["g1", "g2"], {"common": 2})]
    output = calibrate(CalibrationInput(levels, licenses, tickets, [t1, t2]))

    assert output.raw_trajectories[0].raw_observations is raw1
    assert output.raw_trajectories[1].raw_observations is raw2
    assert len(output.round.assignment) == 2
    assert np.isclose(
        output.round.joint_loglikelihood,
        native_loglikelihood(t1, levels[1]) + native_loglikelihood(t2, levels[1]),
    )


def test_joint_score_is_sum_of_independent_native_scores(base_filter, levels):
    tracks = [
        make_track("t1", "d1", "g1", base_filter, seed=1),
        make_track("t2", "d2", "g1", base_filter, seed=2),
    ]
    licenses = [
        DeviceLicense("d1", "g1", ["rare", "common"]),
        DeviceLicense("d2", "g1", ["common", "loose"]),
    ]
    tickets = [Ticket("T", ["g1"], {"rare": 1, "common": 2, "loose": 1})]
    output = calibrate(CalibrationInput(levels, licenses, tickets, tracks))
    expected = sum(
        native_loglikelihood(
            next(tr for tr in tracks if tr.trajectory_id == traj_id),
            next(lv for lv in levels if lv.name == level_name),
        )
        for traj_id, level_name in output.round.configuration
    )
    assert np.isclose(output.round.joint_loglikelihood, expected)


# ---------------------------------------------------------------------------
# Licenses, ticket coverage and simultaneous-use allowances
# ---------------------------------------------------------------------------
def test_unlicensed_level_is_never_assigned(base_filter, levels):
    track = make_track("t1", "d1", "g1", base_filter, seed=1)
    ci = CalibrationInput(
        levels,
        [DeviceLicense("d1", "g1", ["loose"])],
        [Ticket("T", ["g1"], {"rare": 1, "common": 1, "loose": 1})],
        [track],
    )
    output = calibrate(ci)
    assert output.round.assignment == {"t1": "loose"}


def test_group_not_covered_by_ticket_is_infeasible(base_filter, levels):
    track = make_track("t1", "d1", "g2", base_filter, seed=1)
    ci = CalibrationInput(
        levels,
        [DeviceLicense("d1", "g2", ["common"])],
        [Ticket("T", ["g1"], {"common": 1})],
        [track],
    )
    with pytest.raises(NoFeasibleCombination):
        calibrate(ci)


def test_allowance_enforced_without_provisional_output(base_filter, levels):
    tracks = [
        make_track("t1", "d1", "g1", base_filter, seed=1, selected="rare"),
        make_track("t2", "d2", "g1", base_filter, seed=2, selected="rare"),
    ]
    licenses = [
        DeviceLicense("d1", "g1", ["rare"]),
        DeviceLicense("d2", "g1", ["rare"]),
    ]
    ci = CalibrationInput(
        [levels[0]], licenses, [Ticket("T", ["g1"], {"rare": 1})], tracks
    )
    with pytest.raises(NoFeasibleCombination):
        calibrate(ci)


def test_independent_ticket_pools_add_capacity(base_filter, levels):
    tracks = [
        make_track("t1", "d1", "g1", base_filter, seed=1, selected="rare"),
        make_track("t2", "d2", "g1", base_filter, seed=2, selected="rare"),
    ]
    licenses = [
        DeviceLicense("d1", "g1", ["rare"]),
        DeviceLicense("d2", "g1", ["rare"]),
    ]
    ci = CalibrationInput(
        [levels[0]],
        licenses,
        [Ticket("A", ["g1"], {"rare": 1}), Ticket("B", ["g1"], {"rare": 1})],
        tracks,
    )
    output = calibrate(ci)
    assert set(output.round.assignment.values()) == {"rare"}
    assert set(output.round.ticket_attachment.values()) == {"A", "B"}
    for usage in output.round.ticket_usage:
        assert usage.used <= usage.limit


def test_whole_group_shares_one_approved_level(base_filter, levels):
    # Two devices in the same group have conflicting per-track preferences,
    # but the whole group must still run a single approved noise level.
    rare_generator = KalmanFilter(
        transition_matrices=base_filter.transition_matrices,
        transition_covariance=base_filter.transition_covariance,
        initial_state_mean=base_filter.initial_state_mean,
        initial_state_covariance=base_filter.initial_state_covariance,
        observation_covariance=levels[0].observation_covariance,
    )
    tracks = [
        make_track("t1", "d1", "g1", base_filter, seed=1, selected="rare",
                   gen_filter=rare_generator),
        make_track("t2", "d2", "g1", base_filter, seed=2, selected="common"),
    ]
    licenses = [
        DeviceLicense("d1", "g1", ["rare", "common"]),
        DeviceLicense("d2", "g1", ["rare", "common"]),
    ]
    ci = CalibrationInput(
        levels, licenses, [Ticket("T", ["g1"], {"rare": 2, "common": 2})], tracks
    )
    output = calibrate(ci)
    chosen_levels = set(output.round.assignment.values())
    assert len(chosen_levels) == 1
    assert set(output.round.assignment) == {"t1", "t2"}


def test_group_without_common_permitted_level_is_infeasible(base_filter, levels):
    tracks = [
        make_track("t1", "d1", "g1", base_filter, seed=1, selected="rare"),
        make_track("t2", "d2", "g1", base_filter, seed=2, selected="common"),
    ]
    licenses = [
        DeviceLicense("d1", "g1", ["rare"]),
        DeviceLicense("d2", "g1", ["common"]),
    ]
    ci = CalibrationInput(
        levels, licenses, [Ticket("T", ["g1"], {"rare": 1, "common": 1})], tracks
    )
    with pytest.raises(NoFeasibleCombination):
        calibrate(ci)


def test_one_ticket_can_cover_several_groups(base_filter, levels):
    tracks = [
        make_track("t1", "d1", "g1", base_filter, seed=1),
        make_track("t2", "d2", "g2", base_filter, seed=2),
        make_track("t3", "d3", "g3", base_filter, seed=3),
    ]
    licenses = [
        DeviceLicense("d1", "g1", ["common"]),
        DeviceLicense("d2", "g2", ["common"]),
        DeviceLicense("d3", "g3", ["common"]),
    ]
    ci = CalibrationInput(
        levels, licenses, [Ticket("T", ["g1", "g2", "g3"], {"common": 3})], tracks
    )
    output = calibrate(ci)
    assert set(output.round.assignment.values()) == {"common"}
    assert all(u.used <= u.limit for u in output.round.ticket_usage)


def test_rare_level_cannot_be_shared_beyond_approved_quantity(base_filter, levels):
    # Both groups prefer rare, but only one rare allowance exists and the rare
    # ticket covers only g1; the g2 track must fall back to common.
    rare_generator = KalmanFilter(
        transition_matrices=base_filter.transition_matrices,
        transition_covariance=base_filter.transition_covariance,
        initial_state_mean=base_filter.initial_state_mean,
        initial_state_covariance=base_filter.initial_state_covariance,
        observation_covariance=levels[0].observation_covariance,
    )
    tracks = [
        make_track("t1", "d1", "g1", base_filter, seed=1, selected="rare",
                   gen_filter=rare_generator),
        make_track("t2", "d2", "g2", base_filter, seed=2, selected="rare",
                   gen_filter=rare_generator),
    ]
    licenses = [
        DeviceLicense("d1", "g1", ["rare", "common"]),
        DeviceLicense("d2", "g2", ["rare", "common"]),
    ]
    tickets = [
        Ticket("T-rare", ["g1"], {"rare": 1, "common": 2}),
        Ticket("T-common", ["g1", "g2"], {"common": 2}),
    ]
    output = calibrate(CalibrationInput(levels, licenses, tickets, tracks))
    assert output.round.assignment["t1"] == "rare"
    assert output.round.assignment["t2"] == "common"


# ---------------------------------------------------------------------------
# Tie breaking by ledger-registered priority
# ---------------------------------------------------------------------------
def test_ties_follow_registered_priority(base_filter):
    twin_levels = [
        NoiseLevel("a", np.array([[0.25]])),
        NoiseLevel("b", np.array([[0.25]])),
    ]
    track = make_track("t1", "d1", "g1", base_filter, seed=1, selected="a")
    ci = CalibrationInput(
        twin_levels,
        [DeviceLicense("d1", "g1", ["a", "b"])],
        [Ticket("T", ["g1"], {"a": 1, "b": 1})],
        [track],
    )
    service = CalibrationService()
    service.register_priority({"t1": "b"}, {"t1": "a"})
    output = service.calibrate(ci)
    assert output.round.assignment == {"t1": "b"}
    assert output.round.tie_broken is True
    assert output.round.priority_rank == 0


def test_infeasible_registered_combination_is_ignored_in_tie(base_filter):
    twin_levels = [
        NoiseLevel("a", np.array([[0.25]])),
        NoiseLevel("b", np.array([[0.25]])),
    ]
    track = make_track("t1", "d1", "g1", base_filter, seed=1, selected="a")
    ci = CalibrationInput(
        twin_levels,
        [DeviceLicense("d1", "g1", ["a"])],
        [Ticket("T", ["g1"], {"a": 1, "b": 1})],
        [track],
    )
    service = CalibrationService()
    service.register_priority({"t1": "b"}, {"t1": "a"})
    output = service.calibrate(ci)
    assert output.round.assignment == {"t1": "a"}


# ---------------------------------------------------------------------------
# Acceptance archive tracks
# ---------------------------------------------------------------------------
def test_acceptance_track_only_gets_standalone_inspection(base_filter, levels):
    fitting = make_track("t1", "d1", "g1", base_filter, seed=1)
    acceptance = make_track(
        "t9", "d2", "g1", base_filter, seed=99, selected="common", acceptance=True
    )
    ci = CalibrationInput(
        levels,
        [
            DeviceLicense("d1", "g1", ["common"]),
            DeviceLicense("d2", "g1", ["common"]),
        ],
        [Ticket("T", ["g1"], {"common": 2})],
        [fitting, acceptance],
    )
    output = calibrate(ci)
    assert "t9" not in output.round.assignment
    assert all(u.used <= 1 for u in output.round.ticket_usage)
    inspections = output.acceptance_inspections
    assert len(inspections) == 1
    assert inspections[0].trajectory_id == "t9"
    assert inspections[0].standalone is True
    assert np.isclose(
        inspections[0].loglikelihood, native_loglikelihood(acceptance, levels[1])
    )
    # The acceptance value must never enter the formal joint score.
    assert np.isclose(
        output.round.joint_loglikelihood, native_loglikelihood(fitting, levels[1])
    )


# ---------------------------------------------------------------------------
# Order independence, idempotence and crash-safe persistence
# ---------------------------------------------------------------------------
def _two_group_input(base_filter, levels):
    tracks = [
        make_track("t1", "d1", "g1", base_filter, seed=1),
        make_track("t2", "d2", "g2", base_filter, seed=2),
    ]
    licenses = [
        DeviceLicense("d1", "g1", ["rare", "common"]),
        DeviceLicense("d2", "g2", ["common"]),
    ]
    tickets = [
        Ticket("T-rare", ["g1"], {"rare": 1, "common": 1}),
        Ticket("T-common", ["g1", "g2"], {"common": 2}),
    ]
    return CalibrationInput(levels, licenses, tickets, tracks)


def test_shuffled_submission_reopens_same_sealed_product(base_filter, levels):
    ci = _two_group_input(base_filter, levels)
    shuffled = CalibrationInput(
        list(reversed(ci.levels)),
        list(reversed(ci.licenses)),
        list(reversed(ci.tickets)),
        list(reversed(ci.trajectories)),
    )
    assert canonical_input_digest(ci) == canonical_input_digest(shuffled)

    ledger = CalibrationLedger()
    first = ledger.seal(ci)
    second = ledger.seal(shuffled)
    assert first.round_key == second.round_key
    assert first.sealed_at == second.sealed_at
    assert first.configuration == second.configuration


def test_sealed_round_survives_ledger_reopen(tmp_path, base_filter, levels):
    ci = _two_group_input(base_filter, levels)
    ledger_a = CalibrationLedger(str(tmp_path))
    sealed = ledger_a.seal(ci)

    ledger_b = CalibrationLedger(str(tmp_path))
    reopened = ledger_b.reopen(ci)
    assert reopened.round_key == sealed.round_key
    assert reopened.assignment == sealed.assignment
    assert np.isclose(reopened.joint_loglikelihood, sealed.joint_loglikelihood)
    assert reopened.ticket_attachment == sealed.ticket_attachment
    assert reopened.configuration == sealed.configuration


def test_persisted_files_are_atomic_json(tmp_path, base_filter, levels):
    ci = _two_group_input(base_filter, levels)
    ledger = CalibrationLedger(str(tmp_path))
    ledger.seal(ci)
    round_files = os.listdir(os.path.join(str(tmp_path), "rounds"))
    assert len(round_files) == 1
    assert round_files[0].endswith(".json")
    assert not any(name.startswith(".tmp-") for name in os.listdir(str(tmp_path)))
    cache_files = os.listdir(os.path.join(str(tmp_path), "cache"))
    assert len(cache_files) == len(ci.trajectories)


def test_cached_scores_are_reused_without_recomputation(tmp_path, base_filter, levels):
    ci = _two_group_input(base_filter, levels)
    ledger = CalibrationLedger(str(tmp_path))
    ledger.seal(ci)

    fresh = CalibrationLedger(str(tmp_path))
    scorer = fresh._load_scorer(ci)
    track = ci.fitting_trajectories[0]

    import pykalman.awards._scoring as scoring_module

    original = scoring_module.KalmanFilter.loglikelihood

    def boom(self, X):  # pragma: no cover - must never be called
        raise AssertionError("native loglikelihood recomputed despite cache")

    scoring_module.KalmanFilter.loglikelihood = boom
    try:
        cached_value = scorer.score(track, track.selected_level).loglikelihood
    finally:
        scoring_module.KalmanFilter.loglikelihood = original
    assert cached_value < 0


# ---------------------------------------------------------------------------
# Bounded reopen scope with ten times unrelated history
# ---------------------------------------------------------------------------
class _CountingStorage:
    def __init__(self, delegate):
        self.delegate = delegate
        self.cache_reads = 0

    def read(self, relative_path, default):
        if relative_path.startswith("cache/"):
            self.cache_reads += 1
        return self.delegate.read(relative_path, default)

    def write_atomic(self, relative_path, payload):
        return self.delegate.write_atomic(relative_path, payload)

    def append_journal(self, event):
        return self.delegate.append_journal(event)


def test_reopen_scope_bounded_under_unrelated_history(
    tmp_path, base_filter, levels
):
    ledger = CalibrationLedger(str(tmp_path))
    # Ten rounds of unrelated history with two tracks each.
    for round_index in range(10):
        tracks = [
            make_track(
                f"h{round_index}-t1", f"h{round_index}-d1", f"hg{round_index}",
                base_filter, seed=100 + round_index,
            ),
            make_track(
                f"h{round_index}-t2", f"h{round_index}-d2", f"hg{round_index}",
                base_filter, seed=200 + round_index,
            ),
        ]
        ci = CalibrationInput(
            levels,
            [
                DeviceLicense(f"h{round_index}-d1", f"hg{round_index}", ["common"]),
                DeviceLicense(f"h{round_index}-d2", f"hg{round_index}", ["common"]),
            ],
            [Ticket(f"T{round_index}", [f"hg{round_index}"], {"common": 2})],
            tracks,
        )
        ledger.seal(ci)

    scoped = _two_group_input(base_filter, levels)
    reopened = CalibrationLedger(str(tmp_path))
    counter = _CountingStorage(reopened._storage)
    reopened._storage = counter
    scorer = reopened._load_scorer(scoped)

    # Only the two in-scope trajectory cache files are read, never the 20
    # historical ones, regardless of how large the history grows.
    assert counter.cache_reads == len(scoped.trajectories)
    assert all(
        key[0] in {traj.trajectory_id for traj in scoped.trajectories}
        for key in scorer.export_cache()
    )


# ---------------------------------------------------------------------------
# Supplementary tickets only touch related combinations
# ---------------------------------------------------------------------------
def test_supplementary_ticket_only_affects_related_groups(base_filter, levels):
    rare_generator = KalmanFilter(
        transition_matrices=base_filter.transition_matrices,
        transition_covariance=base_filter.transition_covariance,
        initial_state_mean=base_filter.initial_state_mean,
        initial_state_covariance=base_filter.initial_state_covariance,
        observation_covariance=levels[0].observation_covariance,
    )
    tracks = [
        make_track("t1", "d1", "g1", base_filter, seed=1, selected="rare",
                   gen_filter=rare_generator),
        make_track("t2", "d2", "g2", base_filter, seed=2, selected="rare",
                   gen_filter=rare_generator),
    ]
    licenses = [
        DeviceLicense("d1", "g1", ["rare", "common"]),
        DeviceLicense("d2", "g2", ["rare", "common"]),
    ]
    initial_tickets = [
        Ticket("T-rare", ["g1"], {"rare": 1, "common": 1}),
        Ticket("T-common", ["g1", "g2"], {"common": 2}),
    ]
    ci = CalibrationInput(levels, licenses, initial_tickets, tracks)
    service = CalibrationService()
    before = service.calibrate(ci).round
    assert before.assignment == {"t1": "rare", "t2": "common"}

    output = service.supplement(ci, [Ticket("T-g2-rare", ["g2"], {"rare": 1})])
    after = output.round
    assert after.assignment == {"t1": "rare", "t2": "rare"}
    # The unrelated g1 track keeps its exact previous combination.
    assert after.assignment["t1"] == before.assignment["t1"]
    assert any(usage.ticket_id == "T-g2-rare" for usage in after.ticket_usage)


def test_supplement_without_related_combination_keeps_history(base_filter, levels):
    ci = _two_group_input(base_filter, levels)
    service = CalibrationService()
    before = service.calibrate(ci).round
    # A ticket for a group not present cannot change any existing combination.
    output = service.supplement(ci, [Ticket("T-elsewhere", ["gX"], {"common": 1})])
    assert output.round.configuration == before.configuration


# ---------------------------------------------------------------------------
# Sixty groups, three approved levels each, cross-group shared tickets
# ---------------------------------------------------------------------------
def test_sixty_groups_with_shared_tickets_complete(base_filter):
    rng = np.random.RandomState(7)
    levels = [
        NoiseLevel("l0", np.array([[0.05]])),
        NoiseLevel("l1", np.array([[0.25]])),
        NoiseLevel("l2", np.array([[1.0]])),
    ]
    tracks = []
    licenses = []
    for group in range(60):
        group_id = f"g{group:02d}"
        for device in range(2):
            device_id = f"{group_id}-d{device}"
            track_id = f"{group_id}-t{device}"
            tracks.append(
                make_track(
                    track_id, device_id, group_id, base_filter,
                    seed=group * 2 + device, length=20, selected="l0",
                )
            )
            licenses.append(DeviceLicense(device_id, group_id, ["l0", "l1", "l2"]))

    # Three cross-group shared tickets; the scarce l0 allowance forces spread.
    tickets = [
        Ticket("shared-a", [f"g{i:02d}" for i in range(0, 30)],
               {"l0": 30, "l1": 60, "l2": 60}),
        Ticket("shared-b", [f"g{i:02d}" for i in range(30, 60)],
               {"l0": 30, "l1": 60, "l2": 60}),
        Ticket("shared-fallback", [f"g{i:02d}" for i in range(60)],
               {"l1": 120, "l2": 120}),
    ]
    ci = CalibrationInput(levels, licenses, tickets, tracks)
    ledger = CalibrationLedger()
    sealed = ledger.seal(ci)

    assert len(sealed.assignment) == 120
    engine = AllocationEngine()
    assert engine.is_feasible(ci, sealed.assignment)
    for usage in sealed.ticket_usage:
        assert usage.used <= usage.limit

    # Joint score equals the sum of the native per-track values.
    tracks_by_id = {traj.trajectory_id: traj for traj in tracks}
    levels_by_name = {level.name: level for level in levels}
    expected = sum(
        native_loglikelihood(tracks_by_id[traj_id], levels_by_name[level_name])
        for traj_id, level_name in sealed.configuration
    )
    assert np.isclose(sealed.joint_loglikelihood, expected)


# ---------------------------------------------------------------------------
# Model validation
# ---------------------------------------------------------------------------
def test_input_validation_rejects_unknown_references(base_filter, levels):
    track = make_track("t1", "d1", "g1", base_filter, seed=1, selected="ghost")
    ci = CalibrationInput(
        levels, [DeviceLicense("d1", "g1", ["common"])], [], [track]
    )
    with pytest.raises(ValueError, match="unknown level"):
        ci.validate()


def test_duplicate_identifiers_are_rejected(base_filter, levels):
    t1 = make_track("t1", "d1", "g1", base_filter, seed=1)
    t2 = make_track("t1", "d2", "g1", base_filter, seed=2)
    ci = CalibrationInput(
        levels,
        [
            DeviceLicense("d1", "g1", ["common"]),
            DeviceLicense("d2", "g1", ["common"]),
        ],
        [Ticket("T", ["g1"], {"common": 2})],
        [t1, t2],
    )
    with pytest.raises(ValueError, match="trajectory ids must be unique"):
        ci.validate()


def test_configuration_key_is_order_independent():
    key = configuration_key({"b": "x", "a": "y"})
    assert key == (("a", "y"), ("b", "x"))
