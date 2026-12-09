"""End-to-end demonstration of ticket-driven garment composition.

Builds the canonical two-panel scenario (one mirrored panel, a signed center
seam ticket, an unticketed coordinate coincidence, and two materials sharing
the display name ``fabric`` with different configurations), composes the
archived garment, and inspects it through an ordinary pywavefront reader.

Run with the project virtualenv (pywavefront is installed editable there)::

    .venv/bin/python examples/garment_compose.py [output_directory]

The default output directory is ``./garment-demo-output``.
"""

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pywavefront import Wavefront  # noqa: E402
from pywavefront.garment import (  # noqa: E402
    GarmentSession,
    inspect_archive,
    write_demo_project,
)


def main():
    output = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("garment-demo-output")
    project_dir = output / "project"

    write_demo_project(project_dir)
    session = GarmentSession(project_dir)
    assembly = session.compose()

    report = inspect_archive(project_dir / "archive")
    scene = Wavefront(str(assembly.obj_path), collect_faces=True)

    print("Archived garment:", assembly.output_dir)
    print("Counts:", json.dumps(assembly.manifest["counts"], indent=2))
    print("Shared position groups:")
    for group in assembly.shared_groups:
        print("  v%s %s -> %s" % (
            group["position_index"], group["pair_ids"],
            [member["label"] for member in group["members"]]))
    print("Coincident but unticketed position pairs:",
          len(report.coincident_unwelded))
    print("Materials visible to an ordinary OBJ reader:",
          sorted(scene.materials))
    print("Mirrored pieces / winding corrections:",
          [(item["piece_id"], item["mirrored"], item["winding_reversed"])
           for item in assembly.manifest["orientation"]])
    print("Inward faces:", report.inward_faces)
    print("Inspection OK:", report.ok, "problems:", report.problems)

    if not report.ok:
        return 1
    print("Previous legal total is reopenable via "
          "GarmentSession.reopen_last_valid() after a rejected ticket.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
