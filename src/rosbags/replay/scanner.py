# Copyright 2020-2026 Ternaris
# SPDX-License-Identifier: Apache-2.0
"""Reopen physical volumes and scan their records in on-disk order.

The scanners deliberately bypass index-based access: occurrences are numbered
in the order in which their records physically appear in the file.  Every
scanned occurrence and every structural decision is emitted as a read event so
that later diagnostics can be re-verified from the raw read log rather than
from timestamp summaries alone.

"""

from __future__ import annotations

import hashlib
from io import BytesIO
from struct import unpack_from
from typing import TYPE_CHECKING

from rosbags.rosbag1.reader import (
    Header as Rosbag1Header,
    RecordType,
    decompressors as rosbag1_decompressors,
    read_bytes as rosbag1_read_bytes,
    read_uint32 as rosbag1_read_uint32,
)
from rosbags.rosbag2.storage_mcap import (
    McapReader,
    decompress as mcap_decompress,
    read_exact as mcap_read_exact,
    read_string as mcap_read_string,
)

from .model import Format, Occurrence, Origin, ReadEvent

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


def hash_file(path: Path) -> tuple[str, int]:
    """Return sha256 hex digest and size of a file."""
    digest = hashlib.sha256()
    size = 0
    with path.open('rb') as bio:
        while block := bio.read(1 << 20):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def hash_payload(data: bytes) -> str:
    """Return sha256 hex digest of message payload."""
    return hashlib.sha256(data).hexdigest()


def scan_rosbag1(
    origin_id: str,
    order: int,
    path: Path,
) -> tuple[Origin, list[ReadEvent]]:
    """Scan a rosbag1 volume in physical record order."""
    file_hash, file_size = hash_file(path)
    events: list[ReadEvent] = []
    occurrences: list[Occurrence] = []
    topics: set[str] = set()
    conn_topics: dict[int, str] = {}
    indexed = False
    chunk_no = -1
    physical_no = 0

    def event(kind: str, detail: str) -> None:
        events.append(ReadEvent(kind, '', origin_id, None, None, None, None, None, None, detail))

    with path.open('rb') as bio:
        magic = bio.readline().decode()
        if not magic.startswith('#ROSBAG V'):
            msg = f'{path.name}: invalid rosbag1 magic {magic!r}.'
            raise ValueError(msg)
        event('open', f'magic={magic.strip()}')

        bag_header = Rosbag1Header.read(bio, RecordType.BAGHEADER)
        index_pos = bag_header.get_uint64('index_pos')
        indexed = index_pos != 0
        event('metadata', f'index_pos={index_pos} indexed={indexed}')
        padsize = rosbag1_read_uint32(bio)
        bio.seek(padsize, 1)

        while True:
            record_start = bio.tell()
            if not bio.read(4):
                break
            bio.seek(record_start)
            record_header = Rosbag1Header.read(bio)
            op = record_header.get_uint8('op')
            data_size = rosbag1_read_uint32(bio)

            if op == RecordType.CHUNK:
                chunk_no += 1
                compression = record_header.get_string('compression')
                decompressor = rosbag1_decompressors[compression]
                data_pos = bio.tell()
                raw = decompressor(rosbag1_read_bytes(bio, data_size))
                events.append(
                    ReadEvent(
                        'chunk_open',
                        '',
                        origin_id,
                        None,
                        chunk_no,
                        record_start,
                        None,
                        None,
                        None,
                        f'compression={compression} bytes={len(raw)}',
                    ),
                )
                subio = BytesIO(raw)
                while subio.tell() < len(raw):
                    msg_start = subio.tell()
                    inner = Rosbag1Header.read(subio)
                    inner_op = inner.get_uint8('op')
                    if inner_op == RecordType.CONNECTION:
                        cid = inner.get_uint32('conn')
                        topic = inner.get_string('topic')
                        conn_topics[cid] = topic
                        topics.add(topic)
                        _ = subio.seek(rosbag1_read_uint32(subio), 1)
                    elif inner_op == RecordType.MSGDATA:
                        payload_size = rosbag1_read_uint32(subio)
                        payload = rosbag1_read_bytes(subio, payload_size)
                        cid = inner.get_uint32('conn')
                        timestamp = inner.get_time('time')
                        topic = conn_topics[cid]
                        offset = data_pos + msg_start
                        physical_no += 1
                        occurrence = Occurrence(
                            origin_id,
                            physical_no,
                            chunk_no,
                            timestamp,
                            topic,
                            offset,
                            hash_payload(payload),
                        )
                        occurrences.append(occurrence)
                        events.append(
                            ReadEvent(
                                'physical_read',
                                '',
                                origin_id,
                                physical_no,
                                chunk_no,
                                offset,
                                timestamp,
                                topic,
                                None,
                                f'conn={cid} bytes={payload_size}',
                            ),
                        )
                    else:
                        _ = subio.seek(rosbag1_read_uint32(subio), 1)
            elif op == RecordType.IDXDATA:
                indexed = True
                event('index_seen', f'offset={record_start}')
                bio.seek(data_size, 1)
            elif op == RecordType.CONNECTION:
                cid = record_header.get_uint32('conn')
                topic = record_header.get_string('topic')
                conn_topics[cid] = topic
                topics.add(topic)
                bio.seek(data_size, 1)
            else:
                event('record_skip', f'op={op} offset={record_start}')
                bio.seek(data_size, 1)

    origin = Origin(
        origin_id,
        order,
        str(path),
        Format.ROSBAG1,
        indexed,
        file_size,
        file_hash,
        tuple(sorted(topics)),
        tuple(occurrences),
    )
    return origin, events


def scan_mcap(
    origin_id: str,
    order: int,
    path: Path,
) -> tuple[Origin, list[ReadEvent]]:
    """Scan an MCAP volume in physical record order."""
    file_hash, file_size = hash_file(path)
    events: list[ReadEvent] = []
    occurrences: list[Occurrence] = []
    physical_no = 0

    def event(kind: str, detail: str) -> None:
        events.append(ReadEvent(kind, '', origin_id, None, None, None, None, None, None, detail))

    reader = McapReader(path)
    reader.open()
    try:
        indexed = bool(reader.chunks)
        event('open', f'indexed={indexed} chunks={len(reader.chunks)}')
        channel_topics = {cid: channel.topic for cid, channel in reader.channels.items()}
        bio = reader.bio
        assert bio is not None
        bio.seek(reader.data_start)
        end = reader.data_end

        def walk_messages(subio: BytesIO, limit: int, chunk_no: int, chunk_offset: int) -> None:
            nonlocal physical_no
            while subio.tell() < limit:
                in_chunk_offset = subio.tell()
                op = subio.read(1)[0]
                (record_size,) = unpack_from('<Q', mcap_read_exact(subio, 8))
                if op == 0x05:
                    header = mcap_read_exact(subio, 22)
                    (channel_id,) = unpack_from('<H', header, 0)
                    (timestamp,) = unpack_from('<Q', header, 6)
                    payload = mcap_read_exact(subio, record_size - 22)
                    physical_no += 1
                    topic = channel_topics.get(channel_id, f'channel-{channel_id}')
                    occurrence = Occurrence(
                        origin_id,
                        physical_no,
                        chunk_no,
                        timestamp,
                        topic,
                        chunk_offset,
                        hash_payload(payload),
                    )
                    occurrences.append(occurrence)
                    events.append(
                        ReadEvent(
                            'physical_read',
                            '',
                            origin_id,
                            physical_no,
                            chunk_no,
                            chunk_offset,
                            timestamp,
                            topic,
                            None,
                            f'channel={channel_id} in_chunk_offset={in_chunk_offset} '
                            f'bytes={len(payload)}',
                        ),
                    )
                else:
                    subio.seek(record_size, 1)

        chunk_counter = 0
        while bio.tell() < end:
            record_start = bio.tell()
            op = bio.read(1)[0]
            (record_size,) = unpack_from('<Q', mcap_read_exact(bio, 8))
            if op == 0x06:
                record = BytesIO(mcap_read_exact(bio, record_size))
                start_time, end_time, uncompressed_size, crc = unpack_from('<QQQI', record.read(28))
                compression = mcap_read_string(record)
                (compressed_size,) = unpack_from('<Q', record.read(8))
                compressed = mcap_read_exact(record, compressed_size)
                raw = mcap_decompress(compressed, compression, uncompressed_size, crc)
                chunk_no = chunk_counter
                chunk_counter += 1
                events.append(
                    ReadEvent(
                        'chunk_open',
                        '',
                        origin_id,
                        None,
                        chunk_no,
                        record_start,
                        None,
                        None,
                        None,
                        f'compression={compression or "none"} '
                        f'range={start_time}-{end_time} bytes={len(raw)}',
                    ),
                )
                walk_messages(BytesIO(raw), len(raw), chunk_no, record_start)
            elif op == 0x05:
                header = mcap_read_exact(bio, 22)
                (channel_id,) = unpack_from('<H', header, 0)
                (timestamp,) = unpack_from('<Q', header, 6)
                payload = mcap_read_exact(bio, record_size - 22)
                physical_no += 1
                topic = channel_topics.get(channel_id, f'channel-{channel_id}')
                occurrence = Occurrence(
                    origin_id,
                    physical_no,
                    -1,
                    timestamp,
                    topic,
                    record_start,
                    hash_payload(payload),
                )
                occurrences.append(occurrence)
                events.append(
                    ReadEvent(
                        'physical_read',
                        '',
                        origin_id,
                        physical_no,
                        None,
                        record_start,
                        timestamp,
                        topic,
                        None,
                        f'channel={channel_id} bytes={len(payload)} unindexed',
                    ),
                )
            else:
                bio.seek(record_size, 1)
    finally:
        reader.close()

    topics = tuple(sorted({x.topic for x in occurrences}))
    origin = Origin(
        origin_id,
        order,
        str(path),
        Format.MCAP,
        indexed,
        file_size,
        file_hash,
        topics,
        tuple(occurrences),
    )
    return origin, events


def scan_volume(origin_id: str, order: int, path: Path) -> tuple[Origin, list[ReadEvent]]:
    """Reopen a volume and scan it using its detected format."""
    suffix = path.suffix.lower()
    if suffix == '.bag':
        return scan_rosbag1(origin_id, order, path)
    if suffix == '.mcap':
        return scan_mcap(origin_id, order, path)
    msg = f'Unsupported volume format for {path.name}.'
    raise ValueError(msg)


def scan_manifest(
    entries: Iterator[tuple[str, Path]],
) -> tuple[tuple[Origin, ...], list[ReadEvent]]:
    """Scan all signed volumes in the agreed source-volume order."""
    origins: list[Origin] = []
    events: list[ReadEvent] = []
    for order, (origin_id, path) in enumerate(entries):
        origin, origin_events = scan_volume(origin_id, order, path)
        origins.append(origin)
        events.extend(origin_events)
    return tuple(origins), events
