"""pypyr step that records a try that must not settle a step."""
import logging

from pypyr.steps.dsl.receiving import run_attempt

logger = logging.getLogger(__name__)


def run_step(context):
    """Record one attempt receipt.

    Attempt state is stored separately from completion state. A step remains
    pending until a formal completion receipt exists for its stable
    (work order, step) identity.
    """
    logger.debug("started")
    run_attempt(context, __name__)
    logger.debug("done")
