"""pypyr step that consolidates and publishes a work order ledger."""
import logging

from pypyr.steps.dsl.receiving import run_publish

logger = logging.getLogger(__name__)


def run_step(context):
    """Publish one consolidated ledger only when every gate passes.

    On failure the step raises PublishBlocked with the full readiness record
    attached, and also stores it in context['receivingPublishOut'].
    """
    logger.debug("started")
    run_publish(context, __name__)
    logger.debug("done")
