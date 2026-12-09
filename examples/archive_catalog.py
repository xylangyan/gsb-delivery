"""Build an offline point-in-time catalog from archived packets.

Run it against a local packet directory; no object service is contacted.

    python examples/archive_catalog.py DB PACKET_DIR POINT
"""

import json
import sys
from pathlib import Path

from minio.archive import LocalArchive, generate_keypair


def main() -> int:
    """Ingest packets and print a verified catalog."""
    if len(sys.argv) < 4:
        print(__doc__.strip())
        return 2

    database, packet_dir, point = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
    archive = LocalArchive.open(database)
    added = 0
    for path in sorted(packet_dir.rglob("*.json")):
        archive.add_packet(path)
        added += 1

    catalog = archive.catalog(point)
    private_key, public_key = generate_keypair()
    archive.sign(catalog, private_key)
    result = archive.verify(catalog, public_keys=[public_key])

    print(json.dumps({
        "packets": added,
        "objects": len(catalog.objects),
        "entries": len(catalog.entries),
        "verified": result["ok"],
        "problems": result["problems"],
    }, indent=2))
    print(catalog.to_json())
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
