"""用 Uproot 打开旧源库，核验真实周期/正文，并原样抽取 TKey 正文字节。"""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Iterator

import numpy as np
import uproot

from .model import ApprovalRow, SourceBody, Ticket


class SourceVerificationError(RuntimeError):
    """源库实际内容与批准表/票面不一致。"""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@contextmanager
def open_source_directory(source_path: Path) -> Iterator[uproot.reading.ReadOnlyDirectory]:
    """以 Uproot 打开一个源 ROOT 文件，返回根目录句柄。"""
    with uproot.open(str(source_path)) as directory:
        yield directory


def read_stored_payload(file_path: Path, key: uproot.reading.ReadOnlyKey) -> bytes:
    """读取 TKey 数据段在源文件中的原样字节（``fNbytes - fKeylen`` 段）。

    该段就是 ROOT 存储形态的对象正文（本批夹具由 Uproot 以 ZLIB 写入，
    因此通常是压缩流）；搬迁时按字节复制，不做解压/重压缩。
    """
    start = key.data_cursor.index
    length = key.data_compressed_bytes
    with open(file_path, "rb") as handle:
        handle.seek(start)
        chunk = handle.read(length)
    if len(chunk) != length:
        raise SourceVerificationError(
            f"读取 {file_path}::{key.name(cycle=True)} 存储段失败：期望 {length} 字节，实得 {len(chunk)}"
        )
    return chunk


def read_uncompressed_body(key: uproot.reading.ReadOnlyKey) -> bytes:
    """取解压后的完整对象序列化字节，长度应等于 TKey.fObjlen。"""
    chunk, _cursor = key.get_uncompressed_chunk_cursor()
    body = bytes(chunk.raw_data)
    if len(body) != key.fObjlen:
        raise SourceVerificationError(
            f"{key.object_path} 解压正文长度 {len(body)} != fObjlen {key.fObjlen}"
        )
    return body


def histogram_signature(obj: object) -> dict:
    """从 TH1 对象提取可核对的正文特征（本批夹具把标记值放在首个内部 bin）。"""
    values = np.asarray(obj.values(), dtype=float)
    nonzero = values[np.abs(values) > 1e-12]
    return {
        "values": [float(v) for v in values],
        "first": float(values[0]) if values.size else 0.0,
        "max": float(values.max()) if values.size else 0.0,
        "sum": float(values.sum()) if values.size else 0.0,
        "nonzero_count": int(nonzero.size),
    }


def verify_approval_key(
    task_root: Path,
    approval: ApprovalRow,
    directory: uproot.reading.ReadOnlyDirectory,
) -> tuple[uproot.reading.ReadOnlyKey, dict]:
    """按批准表的 路径;正整数周期 取真实键，并核对周期号与正文标记。"""
    try:
        key = directory.key(approval.source_query)
    except uproot.KeyInFileError as exc:
        raise SourceVerificationError(
            f"批准行 {approval.approval_id} 要求 {approval.source_file}::{approval.source_query}，"
            f"但 Uproot 找不到该真实周期键：{exc}"
        ) from exc

    if int(key.fCycle) != approval.cycle:
        raise SourceVerificationError(
            f"批准行 {approval.approval_id} 周期不符：表载 {approval.cycle}，"
            f"键实际 fCycle={key.fCycle}"
        )
    if key.fClassName != approval.hist_class and not key.fClassName.startswith("TH1"):
        raise SourceVerificationError(
            f"批准行 {approval.approval_id} 类型异常：{key.fClassName}（期望 {approval.hist_class}）"
        )

    obj = key.get()
    signature = histogram_signature(obj)
    marker = approval.content_marker
    if int(round(signature["first"])) != marker or int(round(signature["sum"])) != marker:
        raise SourceVerificationError(
            f"批准行 {approval.approval_id} 正文标记不符：期望 {marker}，"
            f"实际 values={signature['values']}（first={signature['first']}, sum={signature['sum']}）"
        )
    return key, signature


def extract_source_body(
    task_root: Path,
    approval: ApprovalRow,
    ticket: Ticket,
    directory: uproot.reading.ReadOnlyDirectory,
) -> SourceBody:
    key, _signature = verify_approval_key(task_root, approval, directory)
    source_path = task_root / approval.source_file
    payload = read_stored_payload(source_path, key)
    body = read_uncompressed_body(key)
    return SourceBody(
        approval_id=approval.approval_id,
        ticket_id=ticket.ticket_id,
        source_file=approval.source_file,
        source_directory=approval.source_directory,
        object_path=approval.object_path,
        cycle=approval.cycle,
        classname=key.fClassName,
        title=key.fTitle,
        key_seek=int(key.fSeekKey),
        stored_payload=payload,
        uncompressed_body=body,
        payload_sha256=sha256_bytes(payload),
        body_sha256=sha256_bytes(body),
    )


def collect_streamer_objects(
    directory: uproot.reading.ReadOnlyDirectory,
    keys: Iterable[uproot.reading.ReadOnlyKey],
) -> list:
    """收集搬迁对象依赖的 TStreamerInfo（与 uproot WritableDirectory.copy_from 同法）。"""
    ro_file = directory.file
    seen_pairs: set[tuple[str, int]] = set()
    streamers: list = []
    for key in keys:
        for streamer in ro_file.streamers_named(key.fClassName):
            batch: list = []
            streamer._dependencies(ro_file.streamers, batch)
            for classname, version in batch:
                pair = (classname, int(version))
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    streamers.append(ro_file.streamer_named(classname, version))
    return streamers


def list_all_keys(directory: uproot.reading.ReadOnlyDirectory) -> list[dict]:
    """列出目录树中全部键（带周期），供成品/源库全量盘点。"""
    inventory: list[dict] = []
    for query in directory.keys(recursive=True, cycle=True):
        key = directory.key(query)
        inventory.append(
            {
                "query": query,
                "name": key.name(cycle=False),
                "cycle": int(key.fCycle),
                "classname": key.fClassName,
                "seek": int(key.fSeekKey),
            }
        )
    return inventory
