"""pypyr step that checks whether a stable step already settled."""
import logging

from pypyr.steps.dsl.receiving import run_check

logger = logging.getLogger(__name__)


def run_step(context):
    """Check completion state by stable work order and step identity.

    Use with the `run` or `skip` decorator to make a pipeline step
    conditional on whether the piece already completed, without ever
    re-processing an already settled piece.
    """
    logger.debug("started")
    run_check(context, __name__)
    logger.debug("done")
