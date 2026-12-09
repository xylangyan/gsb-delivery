"""Regression tests for the hardened WFS 2.0 GetFeature client."""
from unittest import mock
from urllib.parse import parse_qs, urlparse

import pytest

import owslib.feature.wfs200 as wfs200
from owslib.util import ServiceException
from tests.utils import resource_file

WFS20 = "http://www.opengis.net/wfs/2.0"
OWS = "http://www.opengis.net/ows/1.1"


@pytest.fixture
def wfs():
    with open(resource_file("wfs_CUZK_GetCapabilities_2_0_0.xml"), "rb") as handle:
        xml = handle.read()
    return WFS200("http://svc", xml=xml, version="2.0.0")


class Response:
    def __init__(self, status, body, content_type="application/xml"):
        self.status_code = status
        self.content = body
        self.headers = {"Content-Type": content_type}
        self.url = "http://svc"
        self.reason = "OK"

    def iter_content(self, chunk_size=1):
        for offset in range(0, len(self.content), chunk_size):
            yield self.content[offset:offset + chunk_size]

    def close(self):
        pass


GOOD = (
    b'<wfs:FeatureCollection xmlns:wfs="http://www.opengis.net/wfs/2.0" '
    b'numberMatched="0" numberReturned="0"/>'
)
EXCEPTION = (
    b'<ows:ExceptionReport xmlns:ows="http://www.opengis.net/ows/1.1">'
    b'<ows:Exception exceptionCode="InvalidParameterValue">'
    b'<ows:ExceptionText>bad filter</ows:ExceptionText>'
    b'</ows:Exception></ows:ExceptionReport>'
)


def test_filter_is_sent_as_filter_kvp(wfs):
    url = wfs.getGETGetFeatureRequest(
        typename=["CP:CadastralParcel"],
        filter='<fes:Filter xmlns:fes="http://www.opengis.net/fes/2.0"/>',
        maxfeatures=10,
        startindex=20,
        sortby=["id"],
    )
    params = parse_qs(urlparse(url).query)
    assert "filter" in params
    assert "query" not in params
    assert params["startindex"] == ["20"]
    assert params["count"] == ["10"]
    assert params["sortby"] == ["id"]


def test_200_exception_report_raises_service_exception(wfs):
    with mock.patch.object(wfs200.requests, "get", return_value=Response(200, EXCEPTION)):
        with pytest.raises(ServiceException, match="bad filter"):
            wfs.getfeature(typename="CP:CadastralParcel", maxfeatures=5)


def test_large_exception_report_is_not_mistaken_for_data(wfs):
    big = EXCEPTION.replace(
        b"bad filter",
        (b"0123456789" * 4000),  # > 32k payload
    )
    with mock.patch.object(wfs200.requests, "get", return_value=Response(200, big)):
        with pytest.raises(ServiceException):
            wfs.getfeature(typename="CP:CadastralParcel", maxfeatures=5)


def test_414_retries_identical_query_as_post(wfs):
    seen = []

    def get(url, params=None, **kwargs):
        seen.append(("GET", params))
        return Response(414, b"")

    def post(url, data=None, **kwargs):
        seen.append(("POST", data))
        return Response(200, GOOD)

    with mock.patch.object(wfs200.requests, "get", side_effect=get), \
            mock.patch.object(wfs200.requests, "post", side_effect=post):
        wfs.getfeature(
            typename="CP:CadastralParcel",
            filter='<fes:Filter xmlns:fes="http://www.opengis.net/fes/2.0"><fes:ResourceId rid="CP.1"/></fes:Filter>',
            maxfeatures=10,
            startindex=20,
            sortby=["id"],
        )
    assert [method for method, _ in seen] == ["GET", "POST"]
    body = seen[1][1]
    # The POST retry keeps the filter, sort and page window.
    assert b"ResourceId" in body
    assert b"startindex" not in body  # it is an XML attribute, not KVP
    assert b"SortBy" in body


def test_streaming_rejects_exception_in_200_response(wfs):
    with mock.patch.object(wfs200.requests, "get", return_value=Response(200, EXCEPTION)):
        with pytest.raises(ServiceException):
            list(wfs.getfeature_iter(typename="CP:CadastralParcel", maxfeatures=5))


def test_streaming_returns_feature_body(wfs):
    with mock.patch.object(wfs200.requests, "get", return_value=Response(200, GOOD)):
        body = b"".join(
            wfs.getfeature_iter(typename="CP:CadastralParcel", maxfeatures=5, chunk_size=16)
        )
    assert body.startswith(b"<wfs:FeatureCollection")


class WFS200:
    def __new__(cls, url, xml=None, version="2.0.0"):
        from owslib.wfs import WebFeatureService
        return WebFeatureService(url, xml=xml, version=version)
