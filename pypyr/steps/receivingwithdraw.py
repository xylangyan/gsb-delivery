"""pypyr step that retires one approved branch group."""
import logging

from pypyr.steps.dsl.receiving import run_withdraw

logger = logging.getLogger(__name__)


def run_step(context):
    """Withdraw one approved branch group.

    Other approved groups are untouched and keep consolidating.
    """
    logger.debug("started")
    run_withdraw(context, __name__)
    logger.debug("done")
