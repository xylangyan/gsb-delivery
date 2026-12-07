"""把获批正文按规划落点逐字重建为合库 ROOT。

搬迁单位是源 TKey 的**原样存储段字节**（含 ROOT 压缩形态），不经过
直方图模型重序列化，因此成品键的载荷与源键 sha256 完全一致。

Uproot 高层 ``WritableDirectory[...] = obj`` 总会用 ``next_cycle`` 顺序
分配周期，无法保留批准表中的 ``;1`` 与 ``;3`` 之间的 ``;2`` 空缺；而题面
要求未获批的 ``station/h;2`` 在合库中“查不到”。这里复用 Uproot 级联写盘
的同一套 ``Key``/``String``/空闲段分配逻辑（与
``uproot.writing._cascade.CascadingDirectory.add_object`` 逐行同构），
仅把周期改为显式指定，从而在不复制旧库、不隐藏索引的前提下重建目录树
并保留真实批准周期。
"""

from __future__ import annotations

import datetime
import math
from pathlib import Path
from typing import Sequence

import uproot
import uproot.writing._cascade as cascade

from .model import Placement, SourceBody


def _string_record_size(value: str) -> int:
    raw = value.encode(errors="surrogateescape")
    return (5 if len(raw) >= 255 else 1) + len(raw)


def add_verbatim_object_with_cycle(
    directory_casc,
    sink,
    *,
    classname: str,
    name: str,
    title: str,
    raw_data: bytes,
    uncompressed_bytes: int,
    cycle: int,
    big: bool | None = None,
):
    """与 ``CascadingDirectory.add_object`` 同构，但使用显式 ``cycle``。"""
    parent_location = directory_casc._key.location
    strings_size = (
        _string_record_size(classname)
        + _string_record_size(name)
        + _string_record_size(title)
    )

    location = None
    if not big and parent_location < uproot.const.kStartBigFile:
        requested_bytes = (
            uproot.reading._key_format_small.size + strings_size + len(raw_data)
        )
        location = directory_casc._freesegments.allocate(requested_bytes, dry_run=True)
        if location < uproot.const.kStartBigFile:
            directory_casc._freesegments.allocate(requested_bytes, dry_run=False)
        else:
            location = None

    if location is None:
        requested_bytes = (
            uproot.reading._key_format_big.size + strings_size + len(raw_data)
        )
        location = directory_casc._freesegments.allocate(requested_bytes, dry_run=False)

    position = location + (
        uproot.reading._key_format_big.size
        if location >= uproot.const.kStartBigFile
        else uproot.reading._key_format_small.size
    )

    writable_classname = cascade.String(position, classname)
    position += writable_classname.num_bytes
    writable_name = cascade.String(position, name)
    position += writable_name.num_bytes
    writable_title = cascade.String(position, title)
    position += writable_title.num_bytes

    key = cascade.Key(
        location,
        uncompressed_bytes,
        len(raw_data),
        writable_classname,
        writable_name,
        writable_title,
        cycle,
        parent_location,
        location,
        big=big,
    )

    next_key = key.copy_to(directory_casc._data.next_location)
    if (
        directory_casc._data.num_bytes + next_key.num_bytes
        > directory_casc._data.allocation
    ):
        requested_num_bytes = math.ceil(
            1.5 * (directory_casc._data.allocation + next_key.num_bytes + 8)
        )
        directory_casc._reallocate_data(requested_num_bytes)
        next_key = key.copy_to(directory_casc._data.next_location)
    next_key._location = directory_casc._data.next_location
    directory_casc._data.add_key(next_key, incremental=True)

    directory_casc._header.modified_on = datetime.datetime.now()
    key.write(sink)
    sink.write(location + key.num_bytes, raw_data)
    directory_casc.write(sink)
    sink.set_file_length(directory_casc._freesegments.fileheader.end)
    sink.flush()
    return key


def build_merged_library(
    output_path: Path,
    placements: Sequence[Placement],
    bodies_by_approval: dict[str, SourceBody],
    streamer_objects: Sequence,
) -> None:
    """按规划落点创建合库 ROOT，逐字写入全部获批正文。

    只写入规划中的获批对象；不会打开或复制任何整库文件，也不会写入
    未获批周期。
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        output_path.unlink()

    with uproot.recreate(str(output_path)) as root_directory:
        sink = root_directory._file.sink
        file_cascading = root_directory._file._cascading
        if streamer_objects:
            file_cascading.streamers.update_streamers(sink, list(streamer_objects))

        target_dirs: set[str] = set()
        for placement in placements:
            parent_path = placement.target_path.rsplit("/", 1)[0] if "/" in placement.target_path else ""
            if parent_path:
                target_dirs.add(parent_path)
        for directory_path in sorted(target_dirs):
            root_directory.mkdir(directory_path)

        for placement in sorted(placements, key=lambda p: (p.target_path, p.target_cycle)):
            body = bodies_by_approval[placement.approval_id]
            if "/" in placement.target_path:
                dir_path, object_name = placement.target_path.rsplit("/", 1)
                target_directory = root_directory[dir_path]
            else:
                dir_path, object_name = "", placement.target_path
                target_directory = root_directory

            add_verbatim_object_with_cycle(
                target_directory._cascading,
                sink,
                classname=body.classname,
                name=object_name,
                title=body.title,
                raw_data=body.stored_payload,
                uncompressed_bytes=body.body_bytes,
                cycle=placement.target_cycle,
            )
