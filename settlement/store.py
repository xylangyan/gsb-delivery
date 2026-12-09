"""基于 Ion 的 WAL 与快照持久层。

WAL 是只追加文件，采用长度前缀帧：

* 每帧 = 4 字节大端无符号长度 + 一帧二进制 Ion 负载；
* 单事件帧的负载是一个 Ion struct，组提交帧的负载是 Ion list，元素为同组
  事件，整组一次 write/fsync，崩溃时要么整帧可见、要么整帧不存在；
* 长度前缀让半截尾帧可以精确定位并截断，已落盘的完整帧一条不丢。

快照为单个二进制 Ion 文件，``os.replace`` 原子落盘，记录截至 seq 的全部状态，
重启时先载快照再重放其后的 WAL 帧。
"""

from __future__ import annotations

import os
import struct
from pathlib import Path
from typing import Any, Iterator, Optional

from .errors import StoreCorruptionError
from .ionio import dump_one, ion_list, load_one

WAL_NAME = "ledger.ion.bin"
SNAPSHOT_NAME = "snapshot.ion"
SNAPSHOT_TMP = "snapshot.ion.tmp"
SCHEMA_VERSION = 1
_PREFIX = struct.Struct(">I")
_MAX_FRAME = 0xFFFFFFFF


class EventStore:
    def __init__(self, directory: str | os.PathLike[str]):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.wal_path = self.directory / WAL_NAME
        self.snapshot_path = self.directory / SNAPSHOT_NAME
        self._handle: Optional[Any] = None

    def open_wal(self) -> None:
        self._handle = open(self.wal_path, "ab")

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    def _write_frame(self, payload: bytes) -> int:
        if self._handle is None:
            raise StoreCorruptionError("WAL 尚未打开")
        if len(payload) > _MAX_FRAME:
            raise StoreCorruptionError("单帧超过 4 GiB 长度前缀上限")
        seq = self._handle.tell()
        self._handle.write(_PREFIX.pack(len(payload)))
        self._handle.write(payload)
        self._handle.flush()
        os.fsync(self._handle.fileno())
        return seq

    def append(self, event: Any) -> int:
        """序列化并 fsync 一个单事件帧，返回帧起始偏移。"""
        return self._write_frame(dump_one(event, binary=True))

    def append_many(self, events: list[Any]) -> int:
        """组提交：整组事件打包成一个 Ion list 帧，只序列化并 fsync 一次。"""
        return self._write_frame(dump_one(ion_list(values=events), binary=True))

    def append_raw(self, payload: bytes) -> int:
        """测试辅助：写入原始字节，可用于模拟半截帧。"""
        if self._handle is None:
            raise StoreCorruptionError("WAL 尚未打开")
        seq = self._handle.tell()
        self._handle.write(payload)
        self._handle.flush()
        os.fsync(self._handle.fileno())
        return seq

    def iter_frames(self) -> Iterator[tuple[int, Any]]:
        """流式读取完整帧，返回 ``(帧起始偏移, 负载值)``；半截尾帧自动截断。"""
        if not self.wal_path.exists():
            return
        read_block = 64 * 1024
        offset = 0
        with open(self.wal_path, "rb") as handle:
            head = handle.read(4)
            while len(head) == 4:
                frame_start = offset
                length = _PREFIX.unpack(head)[0]
                payload = self._read_exact(handle, length)
                if payload is None:
                    self._truncate_at(frame_start)
                    return
                try:
                    value = load_one(payload)
                except Exception:
                    self._truncate_at(frame_start)
                    return
                yield frame_start, value
                offset = handle.tell()
                head = handle.read(4)
            if head:
                self._truncate_at(offset)

    def _read_exact(self, handle, length: int) -> Optional[bytes]:
        chunks: list[bytes] = []
        remaining = length
        while remaining:
            block = handle.read(min(remaining, 64 * 1024))
            if not block:
                return None
            chunks.append(block)
            remaining -= len(block)
        return b"".join(chunks)

    def _truncate_at(self, offset: int) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None
        with open(self.wal_path, "r+b") as handle:
            handle.truncate(offset)
        self.open_wal()

    def replay(self) -> Iterator[Any]:
        """按顺序重放全部完整事件；组提交帧自动展平，半截尾帧已被截断。"""
        for _, value in self.iter_frames():
            if isinstance(value, list):
                yield from value
            else:
                yield value

    def wal_size(self) -> int:
        return self.wal_path.stat().st_size if self.wal_path.exists() else 0

    def write_snapshot(self, snapshot: Any) -> None:
        tmp_path = self.directory / SNAPSHOT_TMP
        payload = dump_one(snapshot, binary=True)
        with open(tmp_path, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, self.snapshot_path)

    def read_snapshot(self) -> Optional[tuple[Any, int]]:
        if not self.snapshot_path.exists():
            return None
        snapshot = load_one(self.snapshot_path.read_bytes())
        return snapshot, int(snapshot["last_seq"])

    def discard_wal_prefix(self, through_seq: int) -> None:
        """快照安全落盘后，丢弃已并入快照的事件，保留帧边界重写 WAL。"""
        tmp_path = self.directory / (WAL_NAME + ".tmp")
        with open(tmp_path, "wb") as out:
            for _, value in self.iter_frames():
                if isinstance(value, list):
                    kept = [event for event in value if int(event["seq"]) > through_seq]
                    if not kept:
                        continue
                    payload = dump_one(ion_list(values=kept), binary=True)
                else:
                    if int(value["seq"]) <= through_seq:
                        continue
                    payload = dump_one(value, binary=True)
                out.write(_PREFIX.pack(len(payload)))
                out.write(payload)
            out.flush()
            os.fsync(out.fileno())
        if self._handle is not None:
            self._handle.close()
            self._handle = None
        os.replace(tmp_path, self.wal_path)
        self.open_wal()
