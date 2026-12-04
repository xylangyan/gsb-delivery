"""pypyr step that binds a context key under intake ledger tracking.

Behaves like pypyr.steps.set for the binding itself, but the previous binding
(or its absence) is recorded in the intake ledger against a source id. A
later revocation restores the previous binding only when nobody else rebound
the key in the meantime; otherwise the later write is preserved and a
conflict is reported.
"""
import logging

from pypyr.intake import track_set
from pypyr.utils.asserts import assert_key_exists, assert_key_is_truthy

logger = logging.getLogger(__name__)


def run_step(context):
    """Bind a context key and register the binding in the intake ledger.

    Expects input:
        intakeSet:
            source (str): Mandatory. Source/intake number scoping this write.
            key (str): Mandatory. Target context key. May contain formatting
                expressions, e.g. '{bucket}'.
            value (any): Mandatory. Value to bind to the key.
            pipeline (str): Optional. Override the audited pipeline name.
                Defaults to the currently active pipeline scope.

    Args:
        context (pypyr.context.Context): Mandatory. Context-like dict that
            must contain key 'intakeSet'.
    """
    logger.debug("started")
    context.assert_key_has_value(key='intakeSet', caller=__name__)

    step_input = context.get_formatted('intakeSet')

    assert_key_is_truthy(obj=step_input,
                         key='source',
                         caller=__name__,
                         parent='intakeSet')
    assert_key_is_truthy(obj=step_input,
                         key='key',
                         caller=__name__,
                         parent='intakeSet')
    assert_key_exists(obj=step_input,
                      key='value',
                      caller=__name__,
                      parent='intakeSet')

    track_set(context,
              source=step_input['source'],
              key=step_input['key'],
              value=step_input['value'],
              pipeline=step_input.get('pipeline', None))

    logger.debug("done")
