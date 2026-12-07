"""GRIB original-message delivery planner.

Splits a registered set of indivisible source groups into the minimum number
of output GRIB volumes ("册") that can be opened by both downstream readers:

* the observation station opens every volume with cfgrib and requires exactly
  one original field per ``(time, step)`` combination, with no Cartesian
  product holes (phantom missing slots);
* the handover station checks the cfgrib-generated ``valid_time`` coordinate
  field by field and requires each valid time to occur at most once per
  volume (it may recur across volumes).

Messages are copied byte-for-byte; groups are never split and no message is
duplicated to fill a slot.
"""

__version__ = "1.0.0"

from .model import (
    GroupSpec,
    IndivisibleGroupConflict,
    MessageInfo,
    MessageRef,
    Registry,
    VolumeCheck,
    Violation,
)
from .pipeline import run_delivery
from .planner import plan_partition
from .inventory import load_registry, resolve_registry

__all__ = [
    "__version__",
    "GroupSpec",
    "IndivisibleGroupConflict",
    "MessageInfo",
    "MessageRef",
    "Registry",
    "VolumeCheck",
    "Violation",
    "load_registry",
    "resolve_registry",
    "plan_partition",
    "run_delivery",
]
