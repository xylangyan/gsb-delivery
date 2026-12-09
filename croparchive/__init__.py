"""GSB crop-archive toolkit: EXIF-aware, minimum-file JPEG crop publication.

Public entry points:

- :func:`croparchive.manifest.load_manifest` / :func:`manifest_from_dict`
- :func:`croparchive.planner.plan`
- :func:`croparchive.producer.build_bundle`
- :func:`croparchive.verify.detect_existing_defects`
- :func:`croparchive.fixture.build_demo_instance`
"""

from .geometry import Rect, ORIENTATION_CORNER_MAP, displayed_corner_sequence
from .manifest import AuditManifest, load_manifest, manifest_from_dict, apply_ticket
from .planner import Plan, plan
from .producer import BuildResult, build_bundle, catalog_from_delivery
from .verify import detect_existing_defects

__version__ = "1.0.0"

__all__ = [
    "Rect",
    "ORIENTATION_CORNER_MAP",
    "displayed_corner_sequence",
    "AuditManifest",
    "load_manifest",
    "manifest_from_dict",
    "apply_ticket",
    "Plan",
    "plan",
    "BuildResult",
    "build_bundle",
    "catalog_from_delivery",
    "detect_existing_defects",
    "__version__",
]
