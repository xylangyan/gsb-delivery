"""pypyr step that records a deliberate skip without settling the step."""
import logging

from pypyr.steps.dsl.receiving import run_skip

logger = logging.getLogger(__name__)


def run_step(context):
    """Record one deliberate skip receipt.

    A skip is visible in the revision history but leaves the step not done.
    """
    logger.debug("started")
    run_skip(context, __name__)
    logger.debug("done")
