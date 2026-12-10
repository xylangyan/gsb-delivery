from .errors import ResfoParsingError, ResfoSplitError, ResfoWriteError
from .format import Format
from .read import lazy_read, read
from .split import (
    SplitPlan,
    SplitPlanError,
    WorkOrder,
    plan_split,
    write_split,
)
from .types import MESS, ArrayValue, MessType
from .version import __version__
from .write import write

__author__ = "Equinor"
__email__ = "fg_sib-scout@equinor.com"

__all__ = [
    "read",
    "lazy_read",
    "write",
    "Format",
    "MESS",
    "MessType",
    "ResfoParsingError",
    "ResfoWriteError",
    "ResfoSplitError",
    "ArrayValue",
    "WorkOrder",
    "SplitPlan",
    "SplitPlanError",
    "plan_split",
    "write_split",
    "__version__",
]
