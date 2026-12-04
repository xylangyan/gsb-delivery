"""Intake ledger integration tests. Pipelines in ./tests/pipelines/intake.

These exercise nested pype pipelines, formatted keys and failure handlers
using in-memory context lists only - nothing is written to a real repo or
filesystem. The heavy assertions live in the yaml on_failure/step groups so
the pipeline itself proves the take/revoke behaviour.
"""
import logging
from unittest.mock import call

import pytest

from pypyr import pipelinerunner
from pypyr.cache.loadercache import loader_cache
from tests.common.utils import patch_logger


@pytest.fixture
def pipeline_cache_reset():
    """Clear the pipeline loader cache around each test."""
    loader_cache.clear()
    yield
    loader_cache.clear()


def test_parent_child_intake_rollback_keeps_parallel_write(
        pipeline_cache_reset):
    """The failed intake only takes back its own f, keeping parallel f2."""
    with patch_logger('pypyr.steps.echo', logging.NOTIFY) as mock_log:
        with pytest.raises(RuntimeError, match='subsequent validation failed'):
            pipelinerunner.run('tests/pipelines/intake/intake-parent')

    assert mock_log.mock_calls == [call('intake rollback ok')]


def test_swap_rollback_does_not_migrate_archive(pipeline_cache_reset):
    """Revoking a real list swap leaves later archive commits in place."""
    with patch_logger('pypyr.steps.echo', logging.NOTIFY) as mock_log:
        with pytest.raises(RuntimeError, match='post-swap validation failed'):
            pipelinerunner.run('tests/pipelines/intake/intake-swap')

    assert mock_log.mock_calls == [call('swap rollback ok')]


def test_tracked_merge_rolls_back_while_builtin_merge_untracked(
        pipeline_cache_reset):
    """Tracked merge revokes; built-in contextmerge keeps its own semantics."""
    context = pipelinerunner.run('tests/pipelines/intake/intake-merge')

    assert context['tables'] == {'review': ['seed']}
    assert context['name'] == 'old'
    # built-in merge was never tracked, so revocation leaves its writes alone
    assert context['plain'] == ['a', 'b']
    # the ledger is fully auditable afterwards
    assert {e['source'] for e in context['_intakeLedger']} == {'MERGE-1'}
    assert all(e['status'] == 'revoked' for e in context['_intakeLedger'])


def test_later_rebinding_is_reported_as_conflict(pipeline_cache_reset):
    """An independent later replacement survives and is flagged as conflict."""
    context = pipelinerunner.run('tests/pipelines/intake/intake-conflict')

    report = context['intakeRevokeResult']
    assert len(report['conflicts']) == 1
    assert report['conflicts'][0]['path'] == ['review']
    assert context['review'] == ['rebound-by-other-run']
    assert context['_intakeLedger'][0]['status'] == 'conflict'
