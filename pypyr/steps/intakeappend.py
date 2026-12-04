"""pypyr step that appends to a context list under intake ledger tracking.

Behaves like pypyr.steps.append for the list mutation itself, but every append
is recorded in the intake ledger against a source id, so a later revocation
only takes back the items this source registered - even if another run wrote
to the same key in the meantime.

The target key is formatted when the step runs, so the ledger stores the key
that was actually written, not the formatting expression.
"""
import logging

from pypyr.intake import track_append
from pypyr.utils.asserts import assert_key_exists, assert_key_is_truthy

logger = logging.getLogger(__name__)


def run_step(context):
    """Append addMe to a list and register the write in the intake ledger.

    Expects input:
        intakeAppend:
            source (str): Mandatory. Source/intake number scoping this write.
            key (str): Mandatory. Target context key. May contain formatting
                expressions, e.g. '{bucket}'.
            addMe (any): Mandatory. Item to append.
            unpack (bool): Optional. Defaults False. If True, extend the list
                with each item in addMe individually.
            pipeline (str): Optional. Override the audited pipeline name.
                Defaults to the currently active pipeline scope.

    If the target key does not exist, a new list is created and the ledger
    remembers that this source owns the binding.

    Args:
        context (pypyr.context.Context): Mandatory. Context-like dict that
            must contain key 'intakeAppend'.
    """
    logger.debug("started")
    context.assert_key_has_value(key='intakeAppend', caller=__name__)

    step_input = context.get_formatted('intakeAppend')

    assert_key_is_truthy(obj=step_input,
                         key='source',
                         caller=__name__,
                         parent='intakeAppend')
    assert_key_is_truthy(obj=step_input,
                         key='key',
                         caller=__name__,
                         parent='intakeAppend')
    assert_key_exists(obj=step_input,
                      key='addMe',
                      caller=__name__,
                      parent='intakeAppend')

    track_append(context,
                 source=step_input['source'],
                 key=step_input['key'],
                 add_me=step_input['addMe'],
                 pipeline=step_input.get('pipeline', None),
                 unpack=step_input.get('unpack', False))

    logger.debug("done")
