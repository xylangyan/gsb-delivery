"""pypyr step that reports readiness or historic revision views."""
import logging

from pypyr.steps.dsl.receiving import run_report

logger = logging.getLogger(__name__)


def run_step(context):
    """Write readiness and/or per-revision history into context."""
    logger.debug("started")
    run_report(context, __name__)
    logger.debug("done")
