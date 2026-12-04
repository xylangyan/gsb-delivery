"""pypyr step that revokes the still-valid ledger entries of one source.

Revocation replays the inverse of the source's recorded writes, newest first.
Writes that another run has since replaced at the same location are not
clobbered: they stay in the ledger and are reported as conflicts. By default
the step raises pypyr.errors.IntakeConflictError in that case; set
raiseOnConflict to False to get the conflict report back in context instead.
"""
import logging

from pypyr.errors import IntakeConflictError
from pypyr.intake import revoke
from pypyr.utils.asserts import assert_key_is_truthy

logger = logging.getLogger(__name__)


def run_step(context):
    """Revoke all still-valid entries of intakeRevoke.source.

    Expects input:
        intakeRevoke:
            source (str): Mandatory. Source/intake number to revoke.
            raiseOnConflict (bool): Optional. Defaults True. Raise when one or
                more entries could not be revoked because another run changed
                the same binding. When False, the report is still written to
                context and no error is raised.
            resultKey (str): Optional. Defaults 'intakeRevokeResult'. Context
                key under which the {'source', 'revoked', 'conflicts'} report
                is stored.

    Args:
        context (pypyr.context.Context): Mandatory. Context-like dict that
            must contain key 'intakeRevoke'.
    """
    logger.debug("started")
    context.assert_key_has_value(key='intakeRevoke', caller=__name__)

    step_input = context.get_formatted('intakeRevoke')

    assert_key_is_truthy(obj=step_input,
                         key='source',
                         caller=__name__,
                         parent='intakeRevoke')

    source = step_input['source']
    raise_on_conflict = step_input.get('raiseOnConflict', True)
    result_key = step_input.get('resultKey', 'intakeRevokeResult')

    # always write the report first, so an on_failure group can inspect the
    # partial revocation even when the conflict is re-raised afterwards.
    result = revoke(context,
                    source=source,
                    raise_on_conflict=False)
    context[result_key] = result

    logger.info("revoked intake %s: %d revoked, %d conflict(s)",
                source,
                len(result['revoked']),
                len(result['conflicts']))

    if raise_on_conflict and result['conflicts']:
        raise IntakeConflictError(source,
                                  result['conflicts'],
                                  result['revoked'])

    logger.debug("done")
