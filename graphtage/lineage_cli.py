"""The ``graphtage-lineage`` command.

This module exists as the stable console-script target. The report implementation lives in
:mod:`graphtage.lineage`; everything public here is re-exported so that ``from graphtage.lineage_cli import
lineage_report`` works as well.
"""

import sys

from .lineage import *  # noqa: F403
from .lineage import __all__ as _lineage_all
from .lineage import main

__all__ = (*_lineage_all,)


if __name__ == "__main__":
    sys.exit(main())
