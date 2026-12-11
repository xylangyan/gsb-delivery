# This file is part of Radicale - CalDAV and CardDAV server
# Copyright © 2026-2026 The Radicale sync client authors
#
# This library is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Radicale.  If not, see <http://www.gnu.org/licenses/>.

"""Command line entry point: ``python -m syncclient STATE PATH=URL ...``.

Each positional argument maps a local collection name to the Radicale
collection URL it is synced from, for example::

    python -m syncclient ./state.json \\
        /jia/=http://127.0.0.1:5232/jia/ \\
        /yi/=http://127.0.0.1:5232/yi/

Every collection is synced with its own persisted watermark; one broken
collection does not stop the others.
"""

import argparse
import sys
from typing import List, Tuple

from syncclient.client import IncompleteResponseError, RadicaleSyncClient
from syncclient.store import StateStore
from syncclient.transport import UrllibTransport


def _parse_mapping(values: List[str]) -> List[Tuple[str, str]]:
    mappings: List[Tuple[str, str]] = []
    for value in values:
        if "=" not in value:
            raise argparse.ArgumentTypeError(
                "expected COLLECTION=URL, got %r" % value)
        collection, url = value.split("=", 1)
        if not collection or not url:
            raise argparse.ArgumentTypeError(
                "empty collection or URL in %r" % value)
        mappings.append((collection, url))
    return mappings


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Sync Radicale collections with independent watermarks")
    parser.add_argument("state", help="path to the persisted client state")
    parser.add_argument(
        "mappings", nargs="+", metavar="COLLECTION=URL",
        help="local collection name and its Radicale URL")
    parser.add_argument("--login", default="")
    parser.add_argument("--password", default="")
    arguments = parser.parse_args(argv)

    store = StateStore(arguments.state)
    store.load()
    client = RadicaleSyncClient(
        store, UrllibTransport(login=arguments.login,
                               password=arguments.password))
    exit_code = 0
    for collection, url in _parse_mapping(arguments.mappings):
        try:
            receipt = client.sync_collection(collection, url)
        except IncompleteResponseError as exc:
            print("%s: incomplete round: %s" % (collection, exc),
                  file=sys.stderr)
            exit_code = 2
            continue
        print("%s: round=%s status=%s present=%d deleted=%d next_token=%s" % (
            collection, receipt.round_id, receipt.status,
            len(receipt.present_hrefs), len(receipt.deleted_hrefs),
            receipt.next_request_token))
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
