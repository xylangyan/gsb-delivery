"""Batch-held inbound release sample and its deterministic acceptance runner.

Run from the repository root with the project interpreter::

    python -m samples.batch_release
    python run_batch_acceptance.py --root /tmp/gsb-batch-sample

The same scenarios are exercised by ``tests/batch/test_sample_acceptance.py``.
"""

from .scenarios import AcceptanceReport, ScenarioReport, main, run_all, run_scenario_1, run_scenario_2, run_scenario_3

__all__ = [
    "AcceptanceReport",
    "ScenarioReport",
    "main",
    "run_all",
    "run_scenario_1",
    "run_scenario_2",
    "run_scenario_3",
]
