# Copyright 2020-2026 Ternaris
# SPDX-License-Identifier: Apache-2.0
"""End-to-end replay diagnostics tests on real on-disk volumes."""

from __future__ import annotations

import json
import struct
from typing import TYPE_CHECKING, cast

import pytest

from rosbags.interfaces import (
    Connection,
    ConnectionExtRosbag2,
    MessageDefinition,
    MessageDefinitionFormat,
)
from rosbags.replay import (
    CommittedPrefix,
    DivergenceKind,
    Window,
    continuation_decision,
    evaluate_window,
    replay_shift,
    scan_manifest,
    select_windows,
)
from rosbags.replay.__main__ import main
from rosbags.replay.report import build_bundle, render_text
from rosbags.rosbag1 import Writer as Writer1
from rosbags.rosbag2.enums import CompressionMode
from rosbags.rosbag2.storage_mcap import McapWriter
from rosbags.typesys import Stores, get_typestore

if TYPE_CHECKING:
    from pathlib import Path
    from typing import BinaryIO

    from rosbags.replay.model import Origin

MCAP_MAGIC = b'\x89MCAP0\r\n'


def _write_record(bio: BinaryIO, opcode: int, payload: bytes) -> None:
    bio.write(bytes([opcode]) + struct.pack('<Q', len(payload)) + payload)


def _string(text: str) -> bytes:
    data = text.encode()
    return struct.pack('<I', len(data)) + data


def _message_record(channel_id: int, timestamp: int, payload: bytes) -> bytes:
    return struct.pack('<HIQQ', channel_id, 0, timestamp, timestamp) + payload


def _write_unindexed_mcap(path: Path, records: list[tuple[int, int, bytes]]) -> None:
    """Write an MCAP file without summary index or chunks."""
    with path.open('wb') as bio:
        bio.write(MCAP_MAGIC)
        _write_record(bio, 0x01, _string('ros2') + _string('replay-test'))
        _write_record(
            bio,
            0x03,
            struct.pack('<H', 1)
            + _string('std_msgs/msg/String')
            + _string('ros2msg')
            + _string('string data'),
        )
        _write_record(
            bio,
            0x04,
            struct.pack('<HH', 1, 1) + _string('/c') + _string('cdr') + _string(''),
        )
        for channel_id, timestamp, payload in records:
            _write_record(bio, 0x05, _message_record(channel_id, timestamp, payload))
        _write_record(bio, 0x0F, struct.pack('<I', 0))
        _write_record(bio, 0x02, struct.pack('<QQI', 0, 0, 0))
        bio.write(MCAP_MAGIC)


def _write_indexed_mcap(path: Path, records: list[tuple[str, int, bytes]]) -> None:
    """Write an indexed MCAP volume through the shipped writer."""
    bag_dir = path.parent / f'{path.stem}_bag'
    bag_dir.mkdir()
    writer = McapWriter(bag_dir, CompressionMode.NONE)
    connection = Connection(
        1,
        records[0][0],
        'std_msgs/msg/String',
        MessageDefinition(MessageDefinitionFormat.MSG, 'string data'),
        '',
        0,
        ConnectionExtRosbag2('cdr', []),
        None,
    )
    writer.add_msgtype(connection)
    writer.add_connection(connection, offered_qos_profiles='')
    for _topic, timestamp, payload in records:
        writer.write(connection, timestamp, payload)
    writer.close(0, 'metadata')
    produced = bag_dir / f'{bag_dir.name}.mcap'
    produced.replace(path)
    bag_dir.rmdir()


def _write_rosbag1(path: Path) -> None:
    """Write an indexed rosbag1 volume with a same-timestamp connection swap."""
    store = get_typestore(Stores.ROS1_NOETIC)
    writer = Writer1(path)
    with writer:
        conn_a = writer.add_connection('/a', 'std_msgs/msg/String', typestore=store)
        conn_secret_1 = writer.add_connection(
            '/secret',
            'std_msgs/msg/String',
            typestore=store,
            callerid='node-one',
        )
        conn_secret_2 = writer.add_connection(
            '/secret',
            'std_msgs/msg/String',
            typestore=store,
            callerid='node-two',
        )

        def payload(text: str) -> bytes:
            return bytes(
                store.serialize_ros1(
                    store.types['std_msgs/msg/String'](data=text),
                    'std_msgs/msg/String',
                ),
            )

        # Physical order deliberately opposes connection-id order at t=200:
        # the higher-id connection's occurrence is written first.
        writer.write(conn_secret_2, 200, payload('sec-first'))
        writer.write(conn_secret_1, 200, payload('sec-second'))
        writer.write(conn_a, 150, payload('a150'))
        writer.write(conn_a, 250, payload('a250'))


@pytest.fixture
def origins(tmp_path: Path) -> tuple[Origin, ...]:
    """Build three real volumes and scan them in signed order."""
    rosbag1_path = tmp_path / 'r1.bag'
    unindexed_path = tmp_path / 'm1.mcap'
    indexed_path = tmp_path / 'm2.mcap'

    _write_rosbag1(rosbag1_path)
    _write_unindexed_mcap(
        unindexed_path,
        [(1, 300, b'c300'), (1, 100, b'c100')],
    )
    _write_indexed_mcap(
        indexed_path,
        [('/d', 200, b'd200'), ('/d', 400, b'd400')],
    )

    scanned, events = scan_manifest(
        iter(
            [
                ('R1', rosbag1_path),
                ('M1', unindexed_path),
                ('M2', indexed_path),
            ],
        ),
    )
    assert len(events) >= 1
    return scanned


def _windows() -> tuple[Window, ...]:
    shift_topics = {
        'day': ('/a', '/secret', '/c', '/d'),
        'night': ('/a', '/c'),
    }
    return (
        Window('W_wide', 0, 1000, dict(shift_topics)),
        Window('W_mid', 150, 260, dict(shift_topics)),
        Window('W_clean', 0, 160, dict(shift_topics)),
        Window('W_clean2', 240, 1000, dict(shift_topics)),
    )


def test_scan_captures_physical_truth(origins: tuple[Origin, ...]) -> None:
    """Scanner reports index flags, physical numbers and equal timestamps."""
    by_id = {origin.origin_id: origin for origin in origins}
    assert by_id['R1'].indexed is True
    assert by_id['M1'].indexed is False
    assert by_id['M2'].indexed is True

    r1 = by_id['R1'].occurrences
    assert [x.physical_no for x in r1] == [1, 2, 3, 4]
    assert r1[0].timestamp == r1[1].timestamp == 200
    assert r1[0].topic == '/secret'
    assert [x.topic for x in r1[2:]] == ['/a', '/a']

    m1 = by_id['M1'].occurrences
    assert [x.timestamp for x in m1] == [300, 100]
    assert m1[0].physical_no == 1
    assert m1[1].physical_no == 2
    assert m1[0].payload_sha256 != m1[1].payload_sha256

    m2 = by_id['M2'].occurrences
    assert [x.timestamp for x in m2] == [200, 400]
    assert all(origin.file_sha256 for origin in origins)


def test_unindexed_volume_errors_after_real_prefix(origins: tuple[Origin, ...]) -> None:
    """A wide window delivers records before the physical time regression."""
    window = Window('W_wide', 0, 1000, {'night': ('/a', '/c')})
    result = replay_shift(origins, window, 'night')
    assert result.completed is False
    assert 'timestamp order' in (result.error or '')
    assert result.delivered_count >= 1
    divergence = result.divergence
    assert divergence is not None
    assert divergence.kind is DivergenceKind.ORDER
    assert divergence.expected_origin_id == 'M1'
    assert divergence.expected_physical_no == 2
    assert any(e.kind == 'reader_error' and 'timestamp order' in e.detail for e in result.events)
    yield_events = [e for e in result.events if e.kind == 'reader_yield']
    deliver_events = [e for e in result.events if e.kind == 'deliver']
    assert len(yield_events) == len(deliver_events) == result.delivered_count
    error_event = next(e for e in result.events if e.kind == 'reader_error')
    assert error_event.output_index == result.delivered_count


def test_first_divergence_names_shift_channel_origin_physical(
    origins: tuple[Origin, ...],
) -> None:
    """The connection-id swap is pinpointed to concrete physical identities."""
    window = Window('W_mid', 150, 260, {'day': ('/a', '/secret')})
    result = replay_shift(origins, window, 'day')
    divergence = result.divergence
    assert divergence is not None
    assert divergence.kind is DivergenceKind.ORDER
    assert divergence.shift == 'day'
    assert divergence.expected_topic == '/secret'
    assert divergence.expected_origin_id == 'R1'
    assert divergence.expected_physical_no == 1
    assert divergence.observed_origin_id == 'R1'
    assert divergence.observed_physical_no == 2
    assert divergence.observed_topic == '/secret'


def test_cross_volume_tie_break_is_a_divergence(
    origins: tuple[Origin, ...],
) -> None:
    """Equal timestamps across volumes need signed-volume ordering."""
    window = Window('W_mid', 150, 260, {'day': ('/secret', '/d')})
    result = replay_shift(origins, window, 'day')
    divergence = result.divergence
    assert divergence is not None
    assert divergence.kind is DivergenceKind.ORDER
    assert divergence.output_index == 0
    assert divergence.expected_origin_id == 'R1'
    assert divergence.expected_physical_no == 1
    assert divergence.observed_origin_id == 'M2'
    assert divergence.observed_physical_no == 1
    assert divergence.expected_timestamp == divergence.observed_timestamp == 200


def test_prefetch_probe_delivers_nothing(origins: tuple[Origin, ...]) -> None:
    """A prefetch-only preview counts pulls but commits no records."""
    window = Window('W_wide', 0, 1000, {'night': ('/a', '/c')})
    probe = replay_shift(
        origins,
        window,
        'night',
        prefetch_only=True,
        prefetch_budget=1,
    )
    assert probe.prefetch_only is True
    assert probe.delivered_count == 0
    assert probe.prefetched_count == 1
    assert probe.divergence is None
    assert all(e.kind != 'deliver' for e in probe.events)
    assert any(e.kind == 'reader_yield' and e.detail == 'prefetch' for e in probe.events)


def test_window_selection_prefers_max_coverage(origins: tuple[Origin, ...]) -> None:
    """Only windows complete for every shift are selectable, ranked by coverage."""
    usable, all_results = select_windows(origins, _windows())
    names = [result.window.name for result in usable]
    assert names == ['W_clean2', 'W_clean']
    top = usable[0]
    assert top.coverage_count == 3
    assert top.complete_for_all_shifts is True

    by_name = {result.window.name: result for result in all_results}
    assert by_name['W_wide'].complete_for_all_shifts is False
    assert by_name['W_mid'].complete_for_all_shifts is False

    clean = by_name['W_clean']
    night = next(r for r in clean.shift_results if r.shift == 'night')
    day = next(r for r in clean.shift_results if r.shift == 'day')
    assert night.completed
    assert day.completed


def test_shared_occurrence_counts_once_across_shifts(origins: tuple[Origin, ...]) -> None:
    """Whole-volume coverage deduplicates records read by both shifts."""
    window = Window(
        'W_overlap',
        0,
        160,
        {'day': ('/a', '/c'), 'night': ('/a', '/c')},
    )
    result = evaluate_window(origins, window)
    delivered = sum(r.delivered_count for r in result.shift_results)
    assert delivered == 4
    assert result.coverage_count == 2
    assert result.offered_count == 2


def test_continuation_requires_exact_prefix(origins: tuple[Origin, ...]) -> None:
    """Earlier records break the prefix promise; matching windows continue."""
    r1 = next(o for o in origins if o.origin_id == 'R1')
    committed_identity = next(
        x.identity for x in r1.occurrences if x.topic == '/a' and x.timestamp == 150
    )
    prefix = CommittedPrefix('old-report', 'night', (committed_identity,))

    broken = Window('W_clean', 0, 160, {'night': ('/a', '/c')})
    decision_broken = continuation_decision(origins, broken, prefix)
    assert decision_broken.continuable is False
    assert decision_broken.report_id == 'old-report'
    assert 'breaks at position 0' in decision_broken.reason

    matching = Window('W_match', 150, 260, {'night': ('/a', '/c')})
    decision_ok = continuation_decision(origins, matching, prefix)
    assert decision_ok.continuable is True
    assert decision_ok.matched_prefix_len == 1


def test_equal_timestamp_distinct_occurrences_stay_separate(
    origins: tuple[Origin, ...],
) -> None:
    """Same timestamp across volumes keeps distinct physical identities."""
    window = Window(
        'W_tie',
        200,
        201,
        {'day': ('/secret', '/d')},
    )
    result = evaluate_window(origins, window)
    shift_result = result.shift_results[0]
    identities = {(entry[0], entry[1]) for entry in shift_result.delivered}
    assert ('R1', 1) in identities
    assert ('R1', 2) in identities
    assert ('M2', 1) in identities
    timestamps = {entry[2] for entry in shift_result.delivered}
    assert timestamps == {200}


def test_reports_are_rendered_and_cli_writes_artifacts(
    origins: tuple[Origin, ...],
    tmp_path: Path,
) -> None:
    """JSON bundle and text diagnosis are generated from read events."""
    windows = _windows()
    _usable, results = select_windows(
        origins,
        windows,
        prefetch_rules=[('W_wide', ('night',), 1)],
    )
    decisions = [
        continuation_decision(
            origins,
            Window('W_clean', 0, 160, {'night': ('/a', '/c')}),
            CommittedPrefix('old-report', 'night', (('R1', 3),)),
        ),
    ]
    bundle = build_bundle(origins, windows, results, decisions, ())
    text = render_text(origins, results, decisions)
    assert 'FIRST DIVERGENCE' in text
    assert 'prefetch-only' in text
    assert 'open new version' in text
    assert bundle['schema_version'] == 1
    assert len(cast('list[object]', bundle['origins'])) == 3

    spec_path = tmp_path / 'job.json'
    spec = {
        'sources': [{'origin_id': origin.origin_id, 'path': origin.path} for origin in origins],
        'windows': [
            {
                'name': window.name,
                'start': window.start,
                'stop': window.stop,
                'shift_topics': window.shift_topics,
            }
            for window in windows
        ],
        'prefetch': {'W_wide': {'shifts': ['night'], 'budget': 1}},
        'prefixes': [
            {
                'report_id': 'old-report',
                'shift': 'night',
                'identities': [['R1', 3]],
            },
        ],
    }
    spec_path.write_text(json.dumps(spec))
    json_out = tmp_path / 'diag.json'
    text_out = tmp_path / 'diag.txt'
    exit_code = main([str(spec_path), '--json-out', str(json_out), '--text-out', str(text_out)])
    assert exit_code == 0
    loaded = json.loads(json_out.read_text())
    assert loaded['usable_windows_ranked'][0]['name'] == 'W_clean2'
    assert 'Physical volume manifest' in text_out.read_text()
    assert len(loaded['read_events']) > 0
