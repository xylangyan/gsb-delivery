
.. currentmodule:: pykalman

:class:`KalmanFilter`
=====================

.. autoclass:: pykalman.KalmanFilter
    :members:

.. autoclass:: pykalman.sqrt.CholeskyKalmanFilter

.. autoclass:: pykalman.sqrt.BiermanKalmanFilter

:class:`UnscentedKalmanFilter`
==============================

.. autoclass:: pykalman.UnscentedKalmanFilter
    :members:

:class:`AdditiveUnscentedKalmanFilter`
======================================

.. autoclass:: pykalman.AdditiveUnscentedKalmanFilter
    :members:

.. autoclass:: pykalman.sqrt.AdditiveUnscentedKalmanFilter

Split-reel (multi-reel) fitting
===============================

When one survey line is archived across several reels, these helpers fit a
single shared process-noise covariance while each reel keeps its own raw
observations.  Only state-sized boundary messages are exchanged.

.. autoclass:: pykalman.Reel
.. autoclass:: pykalman.Boundary
.. autoclass:: pykalman.WorkOrder
.. autoclass:: pykalman.SplitReelEMResult

.. autofunction:: pykalman.make_work_order
.. autofunction:: pykalman.smooth_split_reels
.. autofunction:: pykalman.em_split_reels
