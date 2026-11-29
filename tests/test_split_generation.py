"""Tests for split wheel generation.

These tests build the generated modules for the two halves of ``station.proto``
without a local protoc, install them into separate import roots, and verify the
runtime behaviour described by the migration: a device-only environment, an
intake-only import order, a combined environment, and interop with the legacy
``acq.edge`` module.
"""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from betterproto.plugin.split import (
    SplitOptionError,
    parse_split_options,
)
from tests.station_schema import make_request


ROOT = Path(__file__).resolve().parent.parent
OWNERS = (
    "owner=acq.edge.Reading=station_wire.acq.edge,"
    "owner=acq.edge.Receipt=station_wire.acq.edge,"
    "owner=acq.edge.Uplink=station_wire.acq.edge,"
    "owner=acq.edge.Packet=station_wire.acq.intake"
)


def _generate(tmp_path: Path, target: str) -> Path:
    from betterproto.plugin.parser import generate_code

    response = generate_code(
        make_request(f"pydantic_dataclasses,split={target},{OWNERS}")
    )
    output = tmp_path / target.replace(".", "_")
    for file in response.file:
        path = output / file.name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(file.content)
    return output


def _generate_legacy(tmp_path: Path) -> Path:
    from betterproto.plugin.parser import generate_code

    response = generate_code(make_request("pydantic_dataclasses"))
    output = tmp_path / "legacy"
    for file in response.file:
        path = output / file.name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(file.content)
    return output


def _merge(*roots: Path, destination: Path) -> Path:
    for root in roots:
        for source in root.rglob("*.py"):
            relative = source.relative_to(root)
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source.read_text())
    return destination


def _python(code: str, *paths: str) -> subprocess.CompletedProcess:
    """Run ``code`` in a fresh interpreter with the generated modules on path.

    A fresh process is required: the generated modules install module level
    proxies and pydantic rebuilds that are intentionally process global, and the
    tests need to observe import-order behaviour from a clean slate.
    """
    env = dict(os.environ)
    # Inherit whatever makes ``betterproto`` importable in this test run so the
    # tests do not depend on a particular virtualenv layout.
    inherited = [entry for entry in sys.path if entry and "site-packages" in entry]
    env["PYTHONPATH"] = os.pathsep.join(
        [str(ROOT / "src"), *paths, *inherited, env.get("PYTHONPATH", "")]
    ).strip(os.pathsep)
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(ROOT),
    )


PACKET_DICT = """
packet = {
    "by_station": {"S1": {"id": "M17", "count": 0}},
    "prior": [
        {
            "packet": {
                "by_station": {"S1": {"id": "M16", "count": 2}},
                "prior": [],
            },
        },
    ],
}
"""


def test_parse_split_options_returns_none_without_split():
    assert parse_split_options(["pydantic_dataclasses"]) is None


def test_parse_split_options_requires_owner_for_every_type():
    options = parse_split_options(
        ["split=wire.device", "owner=acq.edge.Reading=wire.device"]
    )
    assert options is not None
    assert options.module_for_type("acq.edge.Reading") == "wire.device"


def test_parse_split_options_rejects_owner_without_split():
    with pytest.raises(SplitOptionError):
        parse_split_options(["owner=acq.edge.Reading=wire.device"])


def test_generation_without_split_keeps_legacy_layout():
    from betterproto.plugin.parser import generate_code

    response = generate_code(make_request("pydantic_dataclasses"))
    names = [file.name for file in response.file]
    assert "acq/edge/__init__.py" in names
    content = next(
        file.content for file in response.file if file.name == "acq/edge/__init__.py"
    )
    # Legacy modules keep the original imports and do not use the split runtime.
    assert "from __future__ import annotations" not in content
    assert "_split_register" not in content
    assert "__getattr__" not in content
    assert "class Packet(betterproto.Message):" in content


def test_device_wheel_alone_works_and_reports_missing_intake(tmp_path):
    device = _generate(tmp_path, "station_wire.acq.edge")
    result = _python(
        """
        from station_wire.acq.edge import Reading

        reading = Reading(id="M17", count=0)
        data = bytes(reading)
        assert data == b"\\x0a\\x03M17"

        try:
            from station_wire.acq.edge import Receipt
        except ImportError as error:
            print("MISSING", error)
        else:
            raise AssertionError("Receipt should require the intake wheel")

        from station_wire.acq.edge import Reading as ImportedAgain
        assert ImportedAgain is Reading
        parsed = ImportedAgain().parse(data)
        assert parsed.id == "M17"
        assert parsed.count == 0
        """,
        str(device),
    )
    assert result.returncode == 0, result.stderr
    assert "station_wire.acq.intake" in result.stdout


def test_device_wheel_reports_missing_intake_with_legacy_packet_loaded(tmp_path):
    device = _generate(tmp_path, "station_wire.acq.edge")
    legacy = _generate_legacy(tmp_path)
    result = _python(
        """
        import acq.edge as legacy
        assert legacy.Packet is not None

        from station_wire.acq.edge import Reading
        data = bytes(Reading(id="M17", count=0))
        assert legacy.Reading().parse(data).id == "M17"

        try:
            from station_wire.acq.edge import Receipt
        except ImportError as error:
            print("MISSING", error)
        else:
            raise AssertionError("Receipt should require the intake wheel")

        from station_wire.acq.edge import Reading as ImportedAgain
        assert ImportedAgain is Reading
        """,
        str(legacy),
        str(device),
    )
    assert result.returncode == 0, result.stderr
    assert "station_wire.acq.intake" in result.stdout


def test_combined_wheels_support_either_import_order(tmp_path):
    device = _generate(tmp_path, "station_wire.acq.edge")
    intake = _generate(tmp_path, "station_wire.acq.intake")
    site = _merge(device, intake, destination=tmp_path / "site")

    result = _python(
        """
        from station_wire.acq.intake import Packet
        from station_wire.acq.edge import Receipt, Reading

        payload = {
            "by_station": {"S1": {"id": "M17", "count": 0}},
            "prior": [
                {
                    "packet": {
                        "by_station": {"S1": {"id": "M16", "count": 2}},
                        "prior": [],
                    },
                },
            ],
        }
        packet = Packet(**payload)
        assert type(packet) is Packet
        assert type(packet.by_station["S1"]) is Reading
        assert type(packet.prior[0]) is Receipt
        assert type(packet.prior[0].packet) is Packet

        receipt = Receipt(packet={"by_station": {"S1": {"id": "M17", "count": 0}}, "prior": []})
        assert type(receipt.packet) is Packet

        roundtripped = Packet().parse(bytes(packet))
        assert roundtripped.by_station["S1"].id == "M17"
        assert roundtripped.by_station["S1"].count == 0
        assert roundtripped.prior[0].packet.by_station["S1"].id == "M16"
        assert roundtripped.prior[0].packet.by_station["S1"].count == 2
        """,
        str(site),
    )
    assert result.returncode == 0, result.stderr


def test_combined_wheels_report_nested_validation_paths(tmp_path):
    device = _generate(tmp_path, "station_wire.acq.edge")
    intake = _generate(tmp_path, "station_wire.acq.intake")
    site = _merge(device, intake, destination=tmp_path / "site")

    result = _python(
        """
        from pydantic import ValidationError
        from station_wire.acq.edge import Receipt
        from station_wire.acq.intake import Packet

        bad_packet = {
            "by_station": {"S1": {"id": "M17", "count": 0}},
            "prior": [
                {
                    "packet": {
                        "by_station": {"S1": {"id": "M16", "count": "停机"}},
                        "prior": [],
                    },
                },
            ],
        }
        try:
            Packet(**bad_packet)
        except ValidationError as error:
            assert error.errors()[0]["loc"] == (
                "prior",
                0,
                "packet",
                "by_station",
                "S1",
                "count",
            )
        else:
            raise AssertionError("expected validation failure")

        try:
            Receipt(packet=bad_packet)
        except ValidationError as error:
            assert error.errors()[0]["loc"] == (
                "packet",
                "prior",
                0,
                "packet",
                "by_station",
                "S1",
                "count",
            )
        else:
            raise AssertionError("expected validation failure")
        """,
        str(site),
    )
    assert result.returncode == 0, result.stderr


def test_combined_wheels_coexist_with_legacy_module(tmp_path):
    device = _generate(tmp_path, "station_wire.acq.edge")
    intake = _generate(tmp_path, "station_wire.acq.intake")
    legacy = _generate_legacy(tmp_path)
    site = _merge(device, intake, destination=tmp_path / "site")

    result = _python(
        """
        import acq.edge as legacy
        from station_wire.acq.edge import Receipt
        from station_wire.acq.intake import Packet

        payload = {
            "by_station": {"S1": {"id": "M17", "count": 0}},
            "prior": [
                {
                    "packet": {
                        "by_station": {"S1": {"id": "M16", "count": 2}},
                        "prior": [],
                    },
                },
            ],
        }
        packet = Packet(**payload)
        old_packet = legacy.Packet().parse(bytes(packet))
        assert old_packet.by_station["S1"].id == "M17"
        assert old_packet.by_station["S1"].count == 0
        assert old_packet.prior[0].packet.by_station["S1"].id == "M16"
        assert old_packet.prior[0].packet.by_station["S1"].count == 2

        old = legacy.Packet(
            by_station={"S1": {"id": "M17", "count": 0}},
            prior=[
                {
                    "packet": {
                        "by_station": {"S1": {"id": "M16", "count": 2}},
                        "prior": [],
                    },
                },
            ],
        )
        new = Packet().parse(bytes(old))
        assert new.by_station["S1"].id == "M17"
        assert new.prior[0].packet.by_station["S1"].count == 2
        assert type(new) is Packet
        assert type(new.prior[0]) is Receipt
        """,
        str(legacy),
        str(site),
    )
    assert result.returncode == 0, result.stderr


def test_service_registration_resolves_messages_lazily(tmp_path):
    device = _generate(tmp_path, "station_wire.acq.edge")
    intake = _generate(tmp_path, "station_wire.acq.intake")
    site = _merge(device, intake, destination=tmp_path / "site")

    result = _python(
        """
        from station_wire.acq.edge import UplinkBase

        class Service(UplinkBase):
            async def push(self, request):
                return None

        mapping = Service().__mapping__()
        assert list(mapping) == ["/acq.edge.Uplink/Push"]
        handler = mapping["/acq.edge.Uplink/Push"]

        from station_wire.acq.edge import Receipt
        from station_wire.acq.intake import Packet

        assert handler.request_type is Packet
        assert handler.reply_type is Receipt
        """,
        str(site),
    )
    assert result.returncode == 0, result.stderr
