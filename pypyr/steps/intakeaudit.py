"""pypyr step that exposes the intake ledger as a read-only audit view.

The ledger stays inside the context for the life of the run and can be
inspected by source id, actually formatted key and the pipeline that made the
write. This step only copies the ledger into a normal context key; it never
mutates the ledger itself.
"""
import logging

from pypyr.intake import get_ledger, get_sources

logger = logging.getLogger(__name__)


def run_step(context):
    """Write an audit view of the intake ledger into context.

    Expects input:
        intakeAudit:
            source (str): Optional. Filter the view to one source/intake
                number. When omitted, every source is included.
            resultKey (str): Optional. Defaults 'intakeAuditResult'. Context
                key under which the entry list is stored.
            sourcesKey (str): Optional. Defaults 'intakeAuditSources'. Context
                key under which the distinct source ids are stored.

    Args:
        context (pypyr.context.Context): Mandatory. Context-like dict that
            must contain key 'intakeAudit'.
    """
    logger.debug("started")
    context.assert_key_has_value(key='intakeAudit', caller=__name__)

    step_input = context.get_formatted('intakeAudit')

    source = step_input.get('source', None)
    result_key = step_input.get('resultKey', 'intakeAuditResult')
    sources_key = step_input.get('sourcesKey', 'intakeAuditSources')

    context[result_key] = get_ledger(context, source)
    context[sources_key] = get_sources(context)

    logger.debug("done")
