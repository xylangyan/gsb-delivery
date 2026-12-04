"""Split-reel (multi-reel) EM fitting for the standard linear-Gaussian model.

A single physical survey line ("真实测线") may be archived as several reels
("卷"): observations are filed by workstation, so one line can be split across
reels, and some adjacent reels genuinely come from a fresh machine restart
rather than continuing the same hidden-state trajectory.  The work order
records the reel order, whether neighbouring reels continue one state
trajectory or mark a restart, and which original time points were never
reported.

This module fits one process-noise covariance ``Q`` shared by every line while
keeping each reel's raw observations on its own machine.  Only boundary
messages whose size is the state dimension, and state-sized sufficient
statistics, ever cross a boundary; the original observations are never moved.

The per-reel work is delegated to :mod:`pykalman.standard`:

* the forward pass hands the predicted (post-transition) terminal state from
  one reel to the next, so each continued reel starts exactly where a single
  Kalman filter would be at that time;
* the backward Rauch-Tung-Striebel pass hands the smoothed entry state back,
  so the smoothed marginals and the adjacent-state statistics of a real line
  are identical to giving its full valid time series to one
  :class:`pykalman.KalmanFilter`.

Transition statistics are pooled by the true number of transitions to update
the common ``Q``.  A continued boundary is a real transition; a restart
reuses the specified initial distribution and is not; a line with a single
state time contributes no transition.

Only the standard linear model's observation masks, explicitly given per-step
parameters and ordinary finite inputs are supported in this first version.
"""

from collections import namedtuple

import numpy as np

from .standard import (
    KalmanFilter,
    _filter,
    _filter_predict,
    _last_dims,
    _smooth_pair,
    _smooth_update,
)
from .utils import array1d, array2d

_REEL_PARAM_NAMES = (
    "transition_matrices",
    "observation_matrices",
    "transition_covariance",
    "observation_covariance",
    "transition_offsets",
    "observation_offsets",
    "initial_state_mean",
    "initial_state_covariance",
)


Reel = namedtuple("Reel", ["reel_id", "line_id", "observations", "params"])
Boundary = namedtuple("Boundary", ["left_reel_id", "right_reel_id", "restart"])
WorkOrder = namedtuple("WorkOrder", ["reels", "boundaries"])

ForwardMessage = namedtuple(
    "ForwardMessage",
    [
        "left_reel_id",
        "right_reel_id",
        "restart",
        "predicted_mean",
        "predicted_covariance",
    ],
)
TransitionStat = namedtuple(
    "TransitionStat",
    [
        "line_id",
        "reel_id",
        "local_index",
        "residual_outer",
        "variance_term",
        "pairwise_covariance",
        "expected_squared_residual",
    ],
)
ReelSmoothing = namedtuple(
    "ReelSmoothing",
    [
        "reel_id",
        "line_id",
        "observations",
        "transition_matrices",
        "transition_offsets",
        "predicted_state_means",
        "predicted_state_covariances",
        "filtered_state_means",
        "filtered_state_covariances",
        "smoothed_state_means",
        "smoothed_state_covariances",
        "kalman_smoothing_gains",
        "pairwise_covariances",
        "transition_stats",
    ],
)
LineSmoothing = namedtuple(
    "LineSmoothing",
    ["line_id", "reel_ids", "reels", "boundary_messages", "n_transitions"],
)
BoundaryResult = namedtuple(
    "BoundaryResult",
    [
        "left_reel_id",
        "right_reel_id",
        "restart",
        "is_transition",
        "forward_mean",
        "forward_covariance",
        "smoothing_gain",
        "cross_pairwise_covariance",
    ],
)
SplitReelEMResult = namedtuple(
    "SplitReelEMResult",
    [
        "transition_covariance",
        "transition_covariance_history",
        "n_iter",
        "n_transitions",
        "lines",
        "boundaries",
        "transition_contributions",
    ],
)


def make_work_order(reels, boundaries):
    """Validate a work order and package it as a :class:`WorkOrder`.

    Parameters
    ----------
    reels : sequence of Reel
        reels in merge (合卷) order.
    boundaries : sequence of Boundary
        one boundary between every pair of consecutive reels, in the same
        order.  ``restart=True`` means the right reel begins a fresh state
        trajectory and reuses the specified initial distribution; otherwise
        the two reels continue one trajectory and the boundary is a real
        transition.

    Returns
    -------
    work_order : WorkOrder
    """
    reels = tuple(reels)
    boundaries = tuple(boundaries)
    if len(reels) < 1:
        raise ValueError("a work order must contain at least one reel")
    if len(boundaries) != len(reels) - 1:
        raise ValueError(
            "expected %d boundaries for %d reels but got %d"
            % (len(reels) - 1, len(reels), len(boundaries))
        )

    reel_ids = [reel.reel_id for reel in reels]
    if len(set(reel_ids)) != len(reel_ids):
        raise ValueError("reel ids must be unique: %r" % (reel_ids,))

    for boundary, left, right in zip(boundaries, reels[:-1], reels[1:]):
        if boundary.left_reel_id != left.reel_id:
            raise ValueError(
                "boundary left reel %r does not match reel order %r"
                % (boundary.left_reel_id, left.reel_id)
            )
        if boundary.right_reel_id != right.reel_id:
            raise ValueError(
                "boundary right reel %r does not match reel order %r"
                % (boundary.right_reel_id, right.reel_id)
            )
        if not bool(boundary.restart) and left.line_id != right.line_id:
            raise ValueError(
                "reels %r and %r continue one trajectory but belong to "
                "different lines %r and %r"
                % (left.reel_id, right.reel_id, left.line_id, right.line_id)
            )
    return WorkOrder(reels=reels, boundaries=boundaries)


def _masked_observations(observations, n_dim_obs):
    obs = np.ma.asarray(observations, dtype=float)
    if obs.ndim == 1:
        obs = np.ma.asarray(obs)[:, np.newaxis]
    if not isinstance(obs.mask, np.ndarray):
        if obs.mask:
            mask = np.ones(obs.shape, dtype=bool)
        else:
            mask = np.zeros(obs.shape, dtype=bool)
        obs = np.ma.array(np.asarray(obs), mask=mask)
    if obs.shape[1] != n_dim_obs:
        raise ValueError(
            "observation dimension %d does not match model dimension %d"
            % (obs.shape[1], n_dim_obs)
        )
    unmasked = np.asarray(obs[~obs.mask], dtype=float)
    if unmasked.size and not np.isfinite(unmasked).all():
        raise ValueError("only finite, ordinary observations are supported")
    return obs


def _build_reel_filter(
    template, reel, transition_covariance, initial_mean, initial_covariance
):
    """Instantiate the per-reel KalmanFilter from its own record only."""
    params = {name: getattr(template, name) for name in _REEL_PARAM_NAMES}
    params["transition_covariance"] = transition_covariance
    params["initial_state_mean"] = initial_mean
    params["initial_state_covariance"] = initial_covariance
    for name, value in (reel.params or {}).items():
        if name not in _REEL_PARAM_NAMES:
            raise ValueError("unknown per-reel parameter %r" % (name,))
        params[name] = value
    return KalmanFilter(**params)


def _transition_statistics(
    line_id,
    reel_id,
    transition_matrices,
    transition_offsets,
    smoothed_state_means,
    smoothed_state_covariances,
    pairwise_covariances,
):
    """Per-transition summands of :func:`pykalman.standard._em_transition_covariance`."""
    n_timesteps = smoothed_state_means.shape[0]
    stats = []
    for t in range(n_timesteps - 1):
        transition_matrix = _last_dims(transition_matrices, t)
        transition_offset = _last_dims(transition_offsets, t, ndims=1)
        residual = (
            smoothed_state_means[t + 1]
            - np.dot(transition_matrix, smoothed_state_means[t])
            - transition_offset
        )
        residual_outer = np.outer(residual, residual)
        variance_term = (
            np.dot(
                transition_matrix,
                np.dot(smoothed_state_covariances[t], transition_matrix.T),
            )
            + smoothed_state_covariances[t + 1]
        )
        pairwise = pairwise_covariances[t + 1]
        contribution = (
            residual_outer
            + variance_term
            - np.dot(pairwise, transition_matrix.T)
            - np.dot(transition_matrix, pairwise.T)
        )
        stats.append(
            TransitionStat(
                line_id=line_id,
                reel_id=reel_id,
                local_index=t,
                residual_outer=residual_outer,
                variance_term=variance_term,
                pairwise_covariance=pairwise,
                expected_squared_residual=contribution,
            )
        )
    return stats


def _smooth_reel(
    transition_matrices,
    filtered_means,
    filtered_covariances,
    predicted_means,
    predicted_covariances,
    continuation=None,
):
    """RTS smoother for one reel.

    Parameters
    ----------
    continuation : optional tuple
        ``(transition_matrix, boundary_predicted_mean,
        boundary_predicted_covariance, next_smoothed_mean,
        next_smoothed_covariance)`` for a continued boundary, taken from the
        reel on the right.  When ``None`` the reel ends its own trajectory and
        smoothing starts from its filtered terminal state.
    """
    n_timesteps, n_dim_state = filtered_means.shape
    smoothed_means = np.zeros((n_timesteps, n_dim_state))
    smoothed_covariances = np.zeros((n_timesteps, n_dim_state, n_dim_state))
    smoothing_gains = np.zeros((n_timesteps - 1, n_dim_state, n_dim_state))

    if continuation is None:
        smoothed_means[-1] = filtered_means[-1]
        smoothed_covariances[-1] = filtered_covariances[-1]
        start = n_timesteps - 2
    else:
        (
            transition_matrix,
            boundary_pred_mean,
            boundary_pred_covariance,
            next_smoothed_mean,
            next_smoothed_covariance,
        ) = continuation
        (
            smoothed_means[-1],
            smoothed_covariances[-1],
            _boundary_gain,
        ) = _smooth_update(
            transition_matrix,
            filtered_means[-1],
            filtered_covariances[-1],
            boundary_pred_mean,
            boundary_pred_covariance,
            next_smoothed_mean,
            next_smoothed_covariance,
        )
        start = n_timesteps - 2

    for t in range(start, -1, -1):
        transition_matrix = _last_dims(transition_matrices, t)
        (
            smoothed_means[t],
            smoothed_covariances[t],
            smoothing_gains[t],
        ) = _smooth_update(
            transition_matrix,
            filtered_means[t],
            filtered_covariances[t],
            predicted_means[t + 1],
            predicted_covariances[t + 1],
            smoothed_means[t + 1],
            smoothed_covariances[t + 1],
        )
    return smoothed_means, smoothed_covariances, smoothing_gains


def smooth_split_reels(work_order, kf, transition_covariance=None):
    """Filter and smooth every reel, exchanging only state-sized messages.

    Parameters
    ----------
    work_order : WorkOrder
        reel order, restart flags and (masked) observations.
    kf : KalmanFilter
        calibrated template; every parameter except the initial distribution
        and ``Q`` is taken from it.
    transition_covariance : [n_dim_state, n_dim_state] array-like, optional
        the common ``Q`` to use.  Defaults to ``kf.transition_covariance``.

    Returns
    -------
    lines : tuple of LineSmoothing
        native per-reel filter/smoother outputs, within-reel transition
        statistics and the boundary messages actually exchanged.
    """
    if transition_covariance is None:
        transition_covariance = kf.transition_covariance
    transition_covariance = array2d(transition_covariance)
    n_dim_obs = kf.n_dim_obs

    initial_mean = array1d(kf.initial_state_mean)
    initial_covariance = array2d(kf.initial_state_covariance)

    boundary_after = {b.left_reel_id: b for b in work_order.boundaries}
    order = [reel.reel_id for reel in work_order.reels]
    index_of = {reel_id: i for i, reel_id in enumerate(order)}
    line_reel_ids = {}
    for reel in work_order.reels:
        line_reel_ids.setdefault(reel.line_id, []).append(reel.reel_id)

    # ---- forward pass: each reel reads only its own record ----------------
    forwards = {}
    resolved = {}
    for reel in work_order.reels:
        obs = _masked_observations(reel.observations, n_dim_obs)

        prior_mean = initial_mean
        prior_covariance = initial_covariance
        if index_of[reel.reel_id] > 0:
            previous = work_order.reels[index_of[reel.reel_id] - 1]
            boundary = boundary_after[previous.reel_id]
            if not bool(boundary.restart):
                message = forwards[previous.reel_id]["outgoing"]
                prior_mean = message.predicted_mean
                prior_covariance = message.predicted_covariance

        reel_kf = _build_reel_filter(
            kf, reel, transition_covariance, prior_mean, prior_covariance
        )
        (
            trans_matrices,
            trans_offsets,
            reel_q,
            obs_matrices,
            obs_offsets,
            obs_covariance,
            _prior_mean,
            _prior_covariance,
        ) = reel_kf._initialize_parameters()
        resolved[reel.reel_id] = (trans_matrices, trans_offsets, reel_q)

        (
            predicted_means,
            predicted_covariances,
            _kalman_gains,
            filtered_means,
            filtered_covariances,
        ) = _filter(
            trans_matrices,
            obs_matrices,
            reel_q,
            obs_covariance,
            trans_offsets,
            obs_offsets,
            prior_mean,
            prior_covariance,
            obs,
        )
        forwards[reel.reel_id] = dict(
            observations=obs,
            predicted_means=predicted_means,
            predicted_covariances=predicted_covariances,
            filtered_means=filtered_means,
            filtered_covariances=filtered_covariances,
        )

        if reel.reel_id in boundary_after:
            boundary_matrix = _last_dims(trans_matrices, obs.shape[0] - 1)
            boundary_offset = _last_dims(trans_offsets, obs.shape[0] - 1, ndims=1)
            next_mean, next_covariance = _filter_predict(
                boundary_matrix,
                _last_dims(reel_q, obs.shape[0] - 1),
                boundary_offset,
                filtered_means[-1],
                filtered_covariances[-1],
            )
            forwards[reel.reel_id]["outgoing"] = ForwardMessage(
                left_reel_id=reel.reel_id,
                right_reel_id=boundary_after[reel.reel_id].right_reel_id,
                restart=bool(boundary_after[reel.reel_id].restart),
                predicted_mean=next_mean,
                predicted_covariance=next_covariance,
            )

    # ---- backward pass: smoothed entry states are handed back -------------
    reel_smoothings = {}
    for reel in reversed(work_order.reels):
        forward = forwards[reel.reel_id]
        trans_matrices, trans_offsets, _reel_q = resolved[reel.reel_id]
        continuation = None
        if reel.reel_id in boundary_after:
            boundary = boundary_after[reel.reel_id]
            if not bool(boundary.restart):
                right = reel_smoothings[boundary.right_reel_id]
                boundary_matrix = _last_dims(
                    trans_matrices, forward["observations"].shape[0] - 1
                )
                outgoing = forward["outgoing"]
                continuation = (
                    boundary_matrix,
                    outgoing.predicted_mean,
                    outgoing.predicted_covariance,
                    right.smoothed_state_means[0],
                    right.smoothed_state_covariances[0],
                )

        smoothed_means, smoothed_covariances, smoothing_gains = _smooth_reel(
            trans_matrices,
            forward["filtered_means"],
            forward["filtered_covariances"],
            forward["predicted_means"],
            forward["predicted_covariances"],
            continuation=continuation,
        )
        pairwise = _smooth_pair(smoothed_covariances, smoothing_gains)
        stats = _transition_statistics(
            reel.line_id,
            reel.reel_id,
            trans_matrices,
            trans_offsets,
            smoothed_means,
            smoothed_covariances,
            pairwise,
        )
        reel_smoothings[reel.reel_id] = ReelSmoothing(
            reel_id=reel.reel_id,
            line_id=reel.line_id,
            observations=forward["observations"],
            transition_matrices=trans_matrices,
            transition_offsets=trans_offsets,
            predicted_state_means=forward["predicted_means"],
            predicted_state_covariances=forward["predicted_covariances"],
            filtered_state_means=forward["filtered_means"],
            filtered_state_covariances=forward["filtered_covariances"],
            smoothed_state_means=smoothed_means,
            smoothed_state_covariances=smoothed_covariances,
            kalman_smoothing_gains=smoothing_gains,
            pairwise_covariances=pairwise,
            transition_stats=stats,
        )

    lines = []
    for line_id, reel_ids in line_reel_ids.items():
        ordered = [reel_smoothings[rid] for rid in reel_ids]
        line_messages = []
        n_transitions = sum(len(smoothing.transition_stats) for smoothing in ordered)
        for left_id, right_id in zip(reel_ids[:-1], reel_ids[1:]):
            boundary = boundary_after[left_id]
            message = forwards[left_id]["outgoing"]._replace(
                left_reel_id=left_id,
                right_reel_id=right_id,
                restart=bool(boundary.restart),
            )
            line_messages.append(message)
            if not bool(boundary.restart):
                n_transitions += 1
        lines.append(
            LineSmoothing(
                line_id=line_id,
                reel_ids=tuple(reel_ids),
                reels=tuple(ordered),
                boundary_messages=tuple(line_messages),
                n_transitions=n_transitions,
            )
        )
    return tuple(lines)


def _boundary_transition_stat(line, left, right, boundary_gain):
    """Transition contribution of one continued inter-reel boundary."""
    transition_matrix = _last_dims(
        left.transition_matrices, left.observations.shape[0] - 1
    )
    transition_offset = _last_dims(
        left.transition_offsets, left.observations.shape[0] - 1, ndims=1
    )
    cross_pairwise = np.dot(right.smoothed_state_covariances[0], boundary_gain.T)
    residual = (
        right.smoothed_state_means[0]
        - np.dot(transition_matrix, left.smoothed_state_means[-1])
        - transition_offset
    )
    contribution = (
        np.outer(residual, residual)
        + np.dot(
            transition_matrix,
            np.dot(left.smoothed_state_covariances[-1], transition_matrix.T),
        )
        + right.smoothed_state_covariances[0]
        - np.dot(cross_pairwise, transition_matrix.T)
        - np.dot(transition_matrix, cross_pairwise.T)
    )
    return TransitionStat(
        line_id=line.line_id,
        reel_id=left.reel_id,
        local_index=left.observations.shape[0] - 1,
        residual_outer=np.outer(residual, residual),
        variance_term=(
            np.dot(
                transition_matrix,
                np.dot(left.smoothed_state_covariances[-1], transition_matrix.T),
            )
            + right.smoothed_state_covariances[0]
        ),
        pairwise_covariance=cross_pairwise,
        expected_squared_residual=contribution,
    )


def _boundary_gain(left, right, transition_matrix):
    """Lag-one smoothing gain at a continued boundary."""
    return np.dot(
        left.filtered_state_covariances[-1],
        np.dot(
            transition_matrix.T,
            np.linalg.pinv(right.predicted_state_covariances[0]),
        ),
    )


def _pool_transition_covariance(lines, work_order):
    """Sum transition contributions, dividing by the true transition count."""
    n_dim_state = lines[0].reels[0].smoothed_state_covariances.shape[1]
    numerator = np.zeros((n_dim_state, n_dim_state))
    n_transitions = 0
    contributions = []

    for line in lines:
        for smoothing in line.reels:
            for stat in smoothing.transition_stats:
                numerator += stat.expected_squared_residual
                contributions.append(stat)
                n_transitions += 1

        for message in line.boundary_messages:
            if message.restart:
                continue
            left = next(r for r in line.reels if r.reel_id == message.left_reel_id)
            right = next(r for r in line.reels if r.reel_id == message.right_reel_id)
            transition_matrix = _last_dims(
                left.transition_matrices, left.observations.shape[0] - 1
            )
            gain = _boundary_gain(left, right, transition_matrix)
            stat = _boundary_transition_stat(line, left, right, gain)
            numerator += stat.expected_squared_residual
            contributions.append(stat)
            n_transitions += 1

    if n_transitions == 0:
        return None, 0, tuple(contributions)
    return numerator / n_transitions, n_transitions, tuple(contributions)


def _build_boundary_results(lines, work_order):
    results = []
    smoothing_by_reel = {reel.reel_id: reel for line in lines for reel in line.reels}
    for boundary in work_order.boundaries:
        left = smoothing_by_reel[boundary.left_reel_id]
        right = smoothing_by_reel[boundary.right_reel_id]
        if bool(boundary.restart):
            gain = np.zeros_like(left.filtered_state_covariances[-1])
            cross = np.zeros_like(left.smoothed_state_covariances[-1])
        else:
            transition_matrix = _last_dims(
                left.transition_matrices, left.observations.shape[0] - 1
            )
            gain = _boundary_gain(left, right, transition_matrix)
            cross = np.dot(right.smoothed_state_covariances[0], gain.T)
        results.append(
            BoundaryResult(
                left_reel_id=boundary.left_reel_id,
                right_reel_id=boundary.right_reel_id,
                restart=bool(boundary.restart),
                is_transition=not bool(boundary.restart),
                forward_mean=left.filtered_state_means[-1].copy(),
                forward_covariance=left.filtered_state_covariances[-1].copy(),
                smoothing_gain=gain,
                cross_pairwise_covariance=cross,
            )
        )
    return tuple(results)


def em_split_reels(work_order, kf, initial_transition_covariance=None, n_iter=10):
    """Fit one shared process-noise covariance ``Q`` over split reels.

    Every EM iteration solves each reel locally from its own record with the
    native :class:`KalmanFilter` routines, exchanges only state-sized boundary
    messages, then pools the adjacent-state statistics by the true number of
    transitions (continued boundaries count; restarts and single-state lines
    do not).  The smoothed marginals and statistics of any real line are
    identical to a single-string :meth:`KalmanFilter.em` run on that line.

    Parameters
    ----------
    work_order : WorkOrder
        validated work order from :func:`make_work_order`.
    kf : KalmanFilter
        calibrated template; all parameters except ``Q`` are held fixed.
    initial_transition_covariance : [n_dim_state, n_dim_state] array-like
        starting ``Q``.  Defaults to ``kf.transition_covariance``.
    n_iter : int, optional
        number of EM iterations.

    Returns
    -------
    result : SplitReelEMResult
        fitted ``Q`` (with its per-iteration history), the final per-line
        smoothing, the boundary bookkeeping (including whether each boundary
        was treated as a transition) and every transition contribution keyed
        by original reel and local state index.
    """
    if initial_transition_covariance is None:
        transition_covariance = array2d(kf.transition_covariance)
    else:
        transition_covariance = array2d(initial_transition_covariance)

    q_history = [transition_covariance.copy()]
    lines = ()
    n_transitions = 0
    contributions = ()
    # Even with n_iter == 0 a single E-step is run so the boundary bookkeeping
    # and per-reel marginals are available; Q itself is left unchanged.
    for iteration in range(max(1, n_iter)):
        # E-step at the current Q: this smoothing is identical to handing the
        # line's full valid series to one KalmanFilter.
        lines = smooth_split_reels(work_order, kf, transition_covariance)
        updated_q, n_transitions, contributions = _pool_transition_covariance(
            lines, work_order
        )
        if iteration >= n_iter or updated_q is None:
            continue
        # M-step: the shared Q for the next iteration.
        transition_covariance = updated_q
        q_history.append(transition_covariance.copy())

    # ``lines``, ``contributions`` and the boundary material below are the last
    # E-step, evaluated at the Q that produced them; ``transition_covariance``
    # is the updated Q.  For n_iter >= 2 the boundary material therefore
    # reflects the new Q, exactly as a native run would in that iteration.
    boundaries = _build_boundary_results(lines, work_order)

    return SplitReelEMResult(
        transition_covariance=transition_covariance,
        transition_covariance_history=tuple(q_history),
        n_iter=n_iter,
        n_transitions=n_transitions,
        lines=lines,
        boundaries=boundaries,
        transition_contributions=contributions,
    )
