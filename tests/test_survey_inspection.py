"""Spec acceptance bridge for the survey inspection extension.

The full unit suite for the extension lives in ``surveyinspect/`` and is run
with ``pytest surveyinspect``.  This module keeps the specification's worked
examples (area counts 3/5/2 and 3/6/1, the x=9 zero-group point query, the
blocked route diagnosis at x=7 and the three-switch C handover at x=4) part
of the repository's default ``tests`` collection.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from surveyinspect.selfcheck import run_self_checks  # noqa: E402


def test_survey_inspection_spec_checks() -> None:
    results = run_self_checks()
    failures = [result for result in results if not result.ok]
    assert not failures, "\n".join(
        f"{result.name}: {result.detail}" for result in failures
    )
    assert len(results) >= 21
