"""pypyr step that records a formal completion receipt."""
import logging

from pypyr.steps.dsl.receiving import run_receive

logger = logging.getLogger(__name__)


def run_step(context):
    """Record one formal completion receipt for a stable work order step.

    Context:
        receiving:
            root: ledger root directory.
            work_orders: optional work order spec mapping.
        receivingReceipt:
            receipt_id: unique receipt id.
            work_order: stable work order identity.
            step: stable step identity.
            branch: branch identity.
            fields: {field: typed JSON value}.
            material: display material, never used for identity.
            revision: formal revision, defaults 1.
            outcome / actor / source: optional provenance.

    A repeated formal receipt is not applied twice. Pypyr's retry, while,
    foreach, run, skip and swallow decorators still decide when this step
    executes.
    """
    logger.debug("started")
    run_receive(context, __name__)
    logger.debug("done")
