"""Local double of the old ``pygbif.occurrences.search`` HTTP path.

The double replaces ``requests.get`` inside ``pygbif.gbifutils`` with a
parameter-router driven by saved packets.  The real
``pygbif.occurrences.search`` still builds the arguments and performs the
underscore-to-dot transformation, so tests and the wire-check can assert on the
parameters *actually sent* (``country.facetOffset`` and friends) without any
network access.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from typing import Any, Callable
from unittest.mock import patch

from .store import Packet
from .wire import facet_wire_positions

_DOTTED_PAGING = re.compile(r"^(?P<facet>.+)\.facet(Offset|Limit)$")


class DoubleResponse:
    """Minimal stand-in for ``requests.Response`` used by ``gbif_GET``."""

    def __init__(self, payload: Any, status_code: int = 200, content_type: str = "application/json"):
        self._payload = payload
        self.status_code = status_code
        self.headers = {"content-type": content_type}

    def json(self) -> Any:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(f"local double responded {self.status_code}")


def _values_equal(route_value: Any, sent_value: Any) -> bool:
    if isinstance(route_value, (list, tuple)):
        if not isinstance(sent_value, (list, tuple)):
            return False
        return [str(item) for item in route_value] == [str(item) for item in sent_value]
    return str(route_value) == str(sent_value)


class ParamRouter:
    """Routes a captured request to a saved packet by its real params."""

    def __init__(self, routes: list[dict[str, Any]]):
        self.routes = routes
        self.calls: list[dict[str, Any]] = []

    def match_route(self, params: dict[str, Any]) -> dict[str, Any] | None:
        best: dict[str, Any] | None = None
        best_score = -1
        for route in self.routes:
            score = 0
            matched = True
            for key, expected in route["params"].items():
                if key not in params:
                    matched = False
                    break
                if not _values_equal(expected, params[key]):
                    matched = False
                    break
                score += 1
            if matched and score > best_score:
                best = route
                best_score = score
        return best

    def __call__(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> DoubleResponse:
        sent_params = dict(params or {})
        self.calls.append({"url": url, "params": sent_params})
        route = self.match_route(sent_params)
        if route is None:
            return DoubleResponse(
                {"error": "no local-double route matches the sent parameters", "params": sent_params},
                status_code=404,
            )
        responder: Callable[[dict[str, Any]], Any] | None = route.get("responder")
        payload = responder(sent_params) if responder else route["response"]
        return DoubleResponse(payload)


@contextmanager
def patched_search_transport(router: ParamRouter):
    import pygbif.gbifutils as gbifutils

    with patch.object(gbifutils.requests, "get", side_effect=router):
        yield router


def kwargs_from_wire_params(params: dict[str, Any]) -> dict[str, Any]:
    """Convert recorded dotted wire keys back to pygbif ``**kwargs`` names."""
    kwargs: dict[str, Any] = {}
    for key, value in params.items():
        if _DOTTED_PAGING.match(key):
            kwargs[key.replace(".", "_")] = value
        else:
            kwargs[key] = value
    return kwargs


def wire_check_packets(packets: list[Packet]) -> dict[str, Any]:
    """Replay every packet through the real pygbif search with the local double.

    For each packet the call goes through ``occurrences.search`` (including its
    real parameter serialization); the page position extracted from the
    captured sent params must equal the position recorded for the packet.
    """
    routes = [
        {"packet_id": packet.packet_id, "params": packet.params, "response": packet.response}
        for packet in packets
    ]
    router = ParamRouter(routes)
    checks: list[dict[str, Any]] = []

    with patched_search_transport(router):
        from pygbif.occurrences import search as pygbif_search

        for packet in packets:
            expected_positions = facet_wire_positions(packet.params)
            try:
                pygbif_search(**kwargs_from_wire_params(packet.params))
                captured = router.calls[-1]["params"]
                actual_positions = facet_wire_positions(captured)
                position_ok = all(
                    actual_positions.get(facet, {}).get("offset") == position.get("offset")
                    and actual_positions.get(facet, {}).get("limit") == position.get("limit")
                    for facet, position in expected_positions.items()
                )
                facet_wire_keys = {
                    key: captured[key]
                    for key in captured
                    if key.endswith(".facetOffset") or key.endswith(".facetLimit") or key == "facet"
                }
                checks.append(
                    {
                        "packet_id": packet.packet_id,
                        "result_number": packet.result_number,
                        "ok": position_ok,
                        "sent_facet_params": facet_wire_keys,
                        "expected_positions": expected_positions,
                        "actual_positions": actual_positions,
                    }
                )
            except Exception as exc:  # noqa: BLE001 - report replay failures per packet
                checks.append(
                    {
                        "packet_id": packet.packet_id,
                        "result_number": packet.result_number,
                        "ok": False,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )

    return {
        "available": True,
        "transport": "local ParamRouter replacing pygbif.gbifutils.requests.get",
        "calls": len(router.calls),
        "all_ok": bool(checks) and all(check["ok"] for check in checks),
        "checks": checks,
    }
