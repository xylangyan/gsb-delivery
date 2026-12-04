"""pypyr step that merges a Mapping into context under intake tracking.

The built-in pypyr.steps.contextmerge is deliberately left untouched and keeps
its original, untracked semantics. This step performs the same style of merge
for the first-version supported shapes (nested Mappings, lists, plain keys)
while recording every overwrite or list extension in the intake ledger,
scoped to a source id.
"""
import logging

from pypyr.intake import track_merge
from pypyr.utils.asserts import assert_key_is_truthy

logger = logging.getLogger(__name__)


def run_step(context):
    """Merge intakeMerge mapping into context with ledger tracking.

    Expects input:
        intakeMerge:
            source (str): Mandatory. Source/intake number scoping this merge.
            merge (Mapping): Mandatory. The mapping to merge into context.
                Keys and values support the usual pypyr formatting
                expressions; the actually formatted key paths are what ends
                up in the ledger.
            pipeline (str): Optional. Override the audited pipeline name.
                Defaults to the currently active pipeline scope.

    Args:
        context (pypyr.context.Context): Mandatory. Context-like dict that
            must contain key 'intakeMerge'.
    """
    logger.debug("started")
    context.assert_key_has_value(key='intakeMerge', caller=__name__)

    step_input = context.get_formatted('intakeMerge')

    assert_key_is_truthy(obj=step_input,
                         key='source',
                         caller=__name__,
                         parent='intakeMerge')
    assert_key_is_truthy(obj=step_input,
                         key='merge',
                         caller=__name__,
                         parent='intakeMerge')

    track_merge(context,
                source=step_input['source'],
                merge_me=step_input['merge'],
                pipeline=step_input.get('pipeline', None))

    logger.debug("done")
