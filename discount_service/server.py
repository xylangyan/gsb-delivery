"""HTTP surface for the discount service (stdlib only).

Endpoints:
  GET  /api/version                 -> current file version and digest
  GET  /api/window?range=C3:D3[&version=N]
      -> per-cell display string, numeric value, anchor and kind
  GET  /api/revision[?version=N]    -> the openable revised workbook (.xlsx)
  POST /api/approve                 -> publish an approval form as a new version

Every response carries the version number and file digest it was served
from, so a client can pin one version across the web display, the
settlement numbers and the revision copy even while approvals publish.
"""

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .approvals import ApprovalRejected
from .store import DiscountStore

JSON = "application/json; charset=utf-8"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class DiscountHandler(BaseHTTPRequestHandler):
    server_version = "DiscountService/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def store(self):
        return self.server.store

    def log_message(self, *_args):
        pass

    def _send(self, status, body, content_type=JSON, headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status, message):
        self._send(status, {"error": message})

    def do_GET(self):
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        try:
            if parsed.path == "/api/version":
                self._handle_version()
            elif parsed.path == "/api/window":
                self._handle_window(params)
            elif parsed.path == "/api/revision":
                self._handle_revision(params)
            else:
                self._error(404, "unknown endpoint: %s" % parsed.path)
        except KeyError as exc:
            self._error(404, str(exc))
        except ValueError as exc:
            self._error(400, str(exc))

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/api/approve":
            self._error(404, "unknown endpoint: %s" % parsed.path)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, TypeError):
            self._error(400, "request body must be JSON")
            return
        try:
            result = self.store.approve(payload)
        except ApprovalRejected as exc:
            self._send(409, {"published": False, "reason": str(exc)})
            return
        except (ValueError, KeyError) as exc:
            self._error(400, str(exc))
            return
        status = 200 if result["published"] else 409
        self._send(status, result)

    def _handle_version(self):
        version = self.store.get()
        self._send(200, version.info())

    def _version_param(self, params):
        raw = params.get("version", [None])[0]
        return int(raw) if raw is not None else None

    def _handle_window(self, params):
        range_text = params.get("range", [None])[0]
        if not range_text:
            self._error(400, "missing 'range' parameter")
            return
        window = self.store.window(range_text, version=self._version_param(params))
        self._send(200, window)

    def _handle_revision(self, params):
        version = self.store.revision_copy(version=self._version_param(params))
        self._send(
            200,
            version.data,
            content_type=XLSX,
            headers={
                "Content-Disposition": 'attachment; filename="discounts-v%d.xlsx"'
                % version.number,
                "ETag": '"%s"' % version.digest,
                "X-Discount-Version": str(version.number),
            },
        )


def make_server(store, host, port):
    server = ThreadingHTTPServer((host, port), DiscountHandler)
    server.store = store
    return server


def store_from_path(path):
    with open(path, "rb") as fh:
        return DiscountStore(fh.read())


def main(argv=None):
    parser = argparse.ArgumentParser(description="Approved-discount inventory service")
    parser.add_argument("workbook", help="path to the approved discounts .xlsx")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8625)
    args = parser.parse_args(argv)
    store = store_from_path(args.workbook)
    server = make_server(store, args.host, args.port)
    print(
        "serving version %d on http://%s:%d"
        % (store.current_version(), args.host, args.port)
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
