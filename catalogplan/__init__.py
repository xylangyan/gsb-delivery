"""catalogplan — collision-free, minimal-cost, reviewable catalog naming.

Builds submission plans for several book series sharing one catalog
directory. Receiving names come from ebookmeta's real template engine;
each series uses exactly one approved template; collisions are checked on
receiver-side normalized names; issued volumes and signed reserved slots
are never taken over; the whole cold run reads every volume's body at most
once (plus 10% margin) and permitted small changes replan incrementally.
"""

from .normalize import NORMALIZATION_VERSION, normalize_receiver_name
from .manifest import Manifest, ManifestError, load_manifest
from .cache import MetadataCache
from .tracker import ReadTracker
from .planner import Plan, Conflict, PlannedVolume, make_plan
from .apply import apply_plan, check_plan, load_plan, save_plan

__version__ = '1.0.0'
