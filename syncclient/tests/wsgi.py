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

"""Test helpers driving a real Radicale WSGI application in-process."""

import os
import sys
from io import BytesIO
from typing import Any, Dict, List, Optional, Tuple
from wsgiref.util import setup_testing_defaults

from radicale import app, config
from syncclient.transport import (
    SYNC_COLLECTION_TEMPLATE,
    RawResponse,
    Transport,
)


class RadicaleFixture:
    """A Radicale application and the raw HTTP verbs a test scenario needs."""

    def __init__(self, storage_folder: str) -> None:
        configuration = config.load()
        rights_path = os.path.join(storage_folder, "rights")
        os.makedirs(storage_folder, exist_ok=True)
        with open(rights_path, "w", encoding="utf-8") as stream:
            stream.write("[allow all]\nuser: .*\ncollection: .*\n"
                         "permissions: RrWw\n")
        configuration.update({
            "storage": {"filesystem_folder": storage_folder,
                        "filesystem_fsync": "False"},
            "auth": {"type": "none", "delay": "0.001"},
            "rights": {"type": "from_file", "file": rights_path}},
            "test", privileged=True)
        self.application = app.Application(configuration)
        self.storage_folder = storage_folder

    def _request(self, method: str, path: str,
                 data: Optional[str] = None,
                 content_type: str = "text/plain") -> Tuple[int, str]:
        environ: Dict[str, Any] = {}
        payload = data.encode("utf-8") if data is not None else b""
        environ["REQUEST_METHOD"] = method
        environ["PATH_INFO"] = path
        environ["CONTENT_TYPE"] = content_type
        environ["CONTENT_LENGTH"] = str(len(payload))
        environ["wsgi.input"] = BytesIO(payload)
        environ["wsgi.errors"] = sys.stderr
        setup_testing_defaults(environ)
        captured: Dict[str, Any] = {}

        def start_response(status: str, headers: List[Tuple[str, str]]
                           ) -> None:
            captured["status"] = int(status.split(" ", 1)[0])

        body = b"".join(self.application(environ, start_response))
        return captured["status"], body.decode("utf-8")

    def mkcalendar(self, path: str) -> None:
        status, _ = self._request("MKCALENDAR", path)
        assert status == 201, status

    def put(self, path: str, ical_text: str) -> None:
        status, _ = self._request("PUT", path, ical_text,
                                  "text/calendar; charset=utf-8")
        assert status in (201, 204), status

    def delete(self, path: str) -> None:
        status, _ = self._request("DELETE", path)
        assert status in (200, 204), status


class WsgiTransport(Transport):
    """Transport that issues real REPORT requests against a WSGI app."""

    def __init__(self, fixture: RadicaleFixture) -> None:
        self._fixture = fixture
        self.requests: List[Tuple[str, str, str]] = []

    def send_report(self, collection_url: str, token: str,
                    round_tag: str) -> RawResponse:
        self.requests.append((collection_url, token, round_tag))
        body = SYNC_COLLECTION_TEMPLATE.format(token=token)
        status, answer = self._fixture._request(
            "REPORT", collection_url, body, "text/xml; charset=utf-8")
        return RawResponse(status=status, body=answer, round_tag=round_tag)

    @property
    def last_request_token(self) -> str:
        assert self.requests
        return self.requests[-1][1]
