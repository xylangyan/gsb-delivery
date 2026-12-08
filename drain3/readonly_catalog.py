from __future__ import annotations

import argparse
import base64
import csv
import dataclasses
import datetime as datetime_module
import hashlib
import json
import os
import pathlib
import shutil
import tempfile
import zlib
from collections import defaultdict
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

import jsonpickle

from drain3.drain import Drain, Node
from drain3.masking import LogMasker, MaskingInstruction
from drain3.template_miner_config import TemplateMinerConfig


CATALOG_FORMAT = "drain3-readonly-catalog"
CATALOG_FORMAT_VERSION = "1.0"
LEDGER_NAME = "receipts.jsonl"
MANIFEST_NAME = "manifest.json"
STATE_NAME = "drain3_state.bin"
STATE_ALIAS_NAME = "state.bin"
EFFECTIVE_REVIEWS_NAME = "reviews.effective.jsonl"
SUPERSEDED_REVIEWS_NAME = "reviews.superseded.jsonl"
TICKETS_NAME = "tickets.json"
CONFIG_INI_NAME = "drain3.ini"
CONFIG_JSON_NAME = "catalog-config.json"
MERGE_REPORT_NAME = "merge_report.json"
MERGE_MARKDOWN_NAME = "MERGE_CONFLICTS.md"

STRATEGY_ALIASES = {
    "never": "never",
    "tree": "never",
    "tree_only": "never",
    "tree-only": "never",
    "tree_search": "never",
    "tree-search": "never",
    "fast": "never",
    "仅树": "never",
    "只走树": "never",
    "树查": "never",
    "tree_first": "fallback",
    "tree-first": "fallback",
    "tree_then_full": "fallback",
    "tree-then-full": "fallback",
    "fallback": "fallback",
    "on_miss": "fallback",
    "tree_first_then_full": "fallback",
    "先树后全": "fallback",
    "树后全查": "fallback",
    "未命中全查": "fallback",
    "always": "always",
    "full": "always",
    "full_search": "always",
    "full-search": "always",
    "full_scan": "always",
    "linear": "always",
    "全查": "always",
    "始终全查": "always",
    "全量": "always",
    "全量查询": "always",
}

STRING_ID_ALIASES = {
    "row_id": (
        "row_id",
        "id",
        "review_id",
        "order_id",
        "line_id",
        "record_id",
        "复核单id",
        "复核编号",
        "复核单号",
        "行id",
        "单号",
        "编号",
    ),
    "message": (
        "message",
        "log_message",
        "log",
        "line",
        "content",
        "raw_message",
        "text",
        "原始行",
        "原始日志",
        "日志内容",
        "日志",
        "报文",
    ),
    "strategy": (
        "strategy",
        "full_search_strategy",
        "query_strategy",
        "search_strategy",
        "match_strategy",
        "search_mode",
        "query_mode",
        "口径",
        "查询口径",
        "策略",
        "查询策略",
        "匹配策略",
    ),
    "ticket_id": (
        "ticket_id",
        "ticket",
        "ticket_no",
        "signoff_id",
        "approval_id",
        "shift_ticket_id",
        "签单号",
        "签单id",
        "签单编号",
        "签单",
        "班次单",
    ),
    "station": (
        "station",
        "site",
        "shift",
        "station_name",
        "site_name",
        "站",
        "站点",
        "班次",
        "班站",
    ),
    "allowed_cluster_ids": (
        "allowed_cluster_ids",
        "allowed_clusters",
        "permitted_cluster_ids",
        "licensed_cluster_ids",
        "license_cluster_ids",
        "cluster_ids",
        "clusters",
        "许可簇",
        "许可簇id",
        "许可簇编号",
        "授权簇",
        "可用簇",
        "签过的簇",
    ),
    "expected_cluster_id": (
        "expected_cluster_id",
        "expected_id",
        "target_cluster_id",
        "target_id",
        "expected",
        "cluster_id",
        "hit_cluster_id",
        "命中簇",
        "期望簇",
        "目标簇",
        "原命中簇",
    ),
    "revision": ("revision", "version", "rev", "revision_no", "版本", "修订号", "修订"),
    "signer": (
        "signer",
        "signed_by",
        "operator",
        "owner",
        "签收人",
        "签名人",
        "值班人",
    ),
    "issued_at": (
        "issued_at",
        "signed_at",
        "timestamp",
        "issued",
        "签发时间",
        "签收时间",
    ),
    "signature": ("signature", "sign", "signature_value", "签名", "签字"),
    "review_ids": ("review_ids", "row_ids", "review_id_list", "复核单", "复核单id列表"),
}


class ReadonlyCatalogError(RuntimeError):
    pass


class CatalogConflictError(ReadonlyCatalogError):
    def __init__(self, report: Mapping[str, Any]):
        super().__init__(
            "; ".join(
                str(item.get("reason", "conflict"))
                for item in report.get("conflicts", [])
            )
        )
        self.report = dict(report)


@dataclasses.dataclass(frozen=True)
class ReviewRow:
    row_id: str
    message: str
    strategy: str = "fallback"
    ticket_id: Optional[str] = None
    station: Optional[str] = None
    allowed_cluster_ids: Tuple[int, ...] = ()
    expected_cluster_id: Optional[int] = None
    revision: int = 1
    source_file: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)

    @property
    def authorization_ids(self) -> Tuple[int, ...]:
        ids = set(self.allowed_cluster_ids)
        if self.expected_cluster_id is not None:
            ids.add(self.expected_cluster_id)
        return tuple(sorted(ids))


@dataclasses.dataclass(frozen=True)
class SignedTicket:
    ticket_id: str
    station: Optional[str] = None
    signer: Optional[str] = None
    cluster_ids: Tuple[int, ...] = ()
    review_ids: Tuple[str, ...] = ()
    issued_at: Optional[str] = None
    signature: Optional[str] = None
    metadata: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    source_file: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        result = dataclasses.asdict(self)
        result["metadata"] = dict(self.metadata)
        return result


@dataclasses.dataclass
class MatchOutcome:
    row_id: str
    strategy: str
    cluster_id: Optional[int]
    template: Optional[str]
    allowed: bool
    expected_ok: Optional[bool]

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class CatalogBuildResult:
    output: pathlib.Path
    ok: bool
    catalog_id: Optional[str]
    manifest: Dict[str, Any]
    verification: Dict[str, Any]
    conflicts: List[Dict[str, Any]]
    tickets: List[SignedTicket]
    reviews: List[ReviewRow]
    receipts: List[Dict[str, Any]]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "output": str(self.output),
            "ok": self.ok,
            "catalog_id": self.catalog_id,
            "manifest": self.manifest,
            "verification": self.verification,
            "conflicts": self.conflicts,
            "tickets": [ticket.to_dict() for ticket in self.tickets],
            "reviews": [review.to_dict() for review in self.reviews],
            "receipt_count": len(self.receipts),
        }


def utc_now_iso() -> str:
    return (
        datetime_module.datetime.now(datetime_module.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Union[str, pathlib.Path], chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with pathlib.Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=_json_default,
    ).encode("utf-8")


def canonical_hash(value: Any) -> str:
    return sha256_bytes(canonical_json(value))


def _json_default(value: Any) -> Any:
    if dataclasses.is_dataclass(value):
        return dataclasses.asdict(value)
    if isinstance(value, pathlib.Path):
        return str(value)
    if isinstance(value, (set, tuple)):
        return list(value)
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    raise TypeError(f"Object is not JSON serializable: {type(value)!r}")


def fsync_directory(path: Union[str, pathlib.Path]) -> None:
    directory = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def atomic_write_bytes(
    path: Union[str, pathlib.Path],
    data: bytes,
    mode: Optional[int] = None,
    fsync: bool = True,
) -> pathlib.Path:
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    temporary = pathlib.Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        if mode is not None:
            os.chmod(target, mode)
        if fsync:
            fsync_directory(target.parent)
    except Exception:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise
    return target


def hardlink_or_copy(
    source: Union[str, pathlib.Path], target: Union[str, pathlib.Path]
) -> None:
    source_path = pathlib.Path(source)
    target_path = pathlib.Path(target)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if target_path.exists():
        target_path.unlink()
    try:
        os.link(source_path, target_path)
    except OSError:
        shutil.copy2(source_path, target_path)
        if os.name == "posix":
            os.chmod(target_path, stat_mode(source_path))


def stat_mode(path: Union[str, pathlib.Path]) -> int:
    return pathlib.Path(path).stat().st_mode & 0o7777


def make_readonly(path: Union[str, pathlib.Path], directory: bool = False) -> None:
    target = pathlib.Path(path)
    if directory:
        os.chmod(target, 0o555)
    elif target.exists():
        os.chmod(target, 0o444)


def normalize_strategy(value: Any) -> str:
    if value is None or value == "":
        return "fallback"
    key = str(value).strip().lower().replace(" ", "_").replace("-", "_")
    key = key.replace("（", "(").replace("）", ")")
    if key in STRATEGY_ALIASES:
        return STRATEGY_ALIASES[key]
    for alias, normalized in STRATEGY_ALIASES.items():
        if alias in key:
            return normalized
    raise ReadonlyCatalogError(f"Unsupported query strategy: {value!r}")


def parse_cluster_ids(value: Any) -> Tuple[int, ...]:
    if value is None or value == "":
        return ()
    if isinstance(value, bool):
        return (int(value),)
    if isinstance(value, int):
        return (value,)
    if isinstance(value, Mapping):
        for key in ("cluster_ids", "allowed_cluster_ids", "ids", "clusters", "许可簇"):
            if key in value:
                return parse_cluster_ids(value[key])
        return tuple(
            sorted({int(item) for item in value.values() if isinstance(item, int)})
        )
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        ids: List[int] = []
        for item in value:
            ids.extend(parse_cluster_ids(item))
        return tuple(sorted(set(ids)))
    text = str(value).strip()
    if text.startswith("[") or text.startswith("{"):
        try:
            return parse_cluster_ids(json.loads(text))
        except json.JSONDecodeError:
            pass
    numbers = []
    current = []
    for char in text:
        if char.isdigit():
            current.append(char)
        elif current:
            numbers.append(int("".join(current)))
            current = []
    if current:
        numbers.append(int("".join(current)))
    return tuple(sorted(set(numbers)))


def pick_record_value(record: Mapping[str, Any], names: Sequence[str]) -> Any:
    lower_keys = {str(key).strip().lower(): key for key in record.keys()}
    for name in names:
        if name in record:
            value = record[name]
            if value is not None and value != "":
                return value
        lowered = name.strip().lower()
        if lowered in lower_keys:
            key = lower_keys[lowered]
            value = record[key]
            if value is not None and value != "":
                return value
    return None


def _read_json_records(path: pathlib.Path) -> List[Mapping[str, Any]]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            return [dict(row) for row in csv.DictReader(handle)]
    if path.suffix.lower() == ".jsonl":
        records = []
        for line_number, line in enumerate(text.splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ReadonlyCatalogError(
                    f"Invalid JSONL record in {path}:{line_number}: {exc}"
                ) from exc
            if not isinstance(record, Mapping):
                raise ReadonlyCatalogError(
                    f"JSONL record in {path}:{line_number} is not an object"
                )
            records.append(record)
        return records
    parsed = json.loads(text)
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, Mapping)]
    if isinstance(parsed, Mapping):
        for key in (
            "reviews",
            "rows",
            "orders",
            "tickets",
            "records",
            "items",
            "复核单",
            "复核记录",
            "签单",
            "签单列表",
        ):
            value = parsed.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, Mapping)]
    raise ReadonlyCatalogError(f"Unsupported JSON record container in {path}")


def review_from_record(
    record: Mapping[str, Any], source_file: Optional[str] = None
) -> ReviewRow:
    row_id = pick_record_value(record, STRING_ID_ALIASES["row_id"])
    message = pick_record_value(record, STRING_ID_ALIASES["message"])
    if row_id is None:
        raise ReadonlyCatalogError(
            f"Review row is missing an id: {canonical_json(record).decode()}"
        )
    if message is None:
        raise ReadonlyCatalogError(f"Review row {row_id} is missing a log message")
    expected_raw = pick_record_value(record, STRING_ID_ALIASES["expected_cluster_id"])
    expected = None if expected_raw is None else int(parse_cluster_ids(expected_raw)[0])
    revision_raw = pick_record_value(record, STRING_ID_ALIASES["revision"])
    revision = int(revision_raw) if revision_raw is not None else 1
    allowed_raw = pick_record_value(record, STRING_ID_ALIASES["allowed_cluster_ids"])
    ticket_id = pick_record_value(record, STRING_ID_ALIASES["ticket_id"])
    station = pick_record_value(record, STRING_ID_ALIASES["station"])
    strategy_raw = pick_record_value(record, STRING_ID_ALIASES["strategy"])
    return ReviewRow(
        row_id=str(row_id),
        message=str(message),
        strategy=normalize_strategy(strategy_raw),
        ticket_id=None if ticket_id is None else str(ticket_id),
        station=None if station is None else str(station),
        allowed_cluster_ids=parse_cluster_ids(allowed_raw),
        expected_cluster_id=expected,
        revision=revision,
        source_file=source_file,
    )


def ticket_from_record(
    record: Mapping[str, Any], source_file: Optional[str] = None
) -> SignedTicket:
    ticket_id = pick_record_value(record, STRING_ID_ALIASES["ticket_id"])
    if ticket_id is None:
        raise ReadonlyCatalogError(
            f"Signed ticket is missing an id: {canonical_json(record).decode()}"
        )
    cluster_ids = parse_cluster_ids(
        pick_record_value(record, STRING_ID_ALIASES["allowed_cluster_ids"])
    )
    review_ids_raw = pick_record_value(record, STRING_ID_ALIASES["review_ids"])
    review_ids: Tuple[str, ...] = ()
    if isinstance(review_ids_raw, str):
        try:
            parsed_review_ids = json.loads(review_ids_raw)
            review_ids = tuple(str(item) for item in parsed_review_ids)
        except json.JSONDecodeError:
            review_ids = tuple(
                item.strip() for item in re_split(review_ids_raw) if item.strip()
            )
    elif isinstance(review_ids_raw, Sequence):
        review_ids = tuple(str(item) for item in review_ids_raw)
    return SignedTicket(
        ticket_id=str(ticket_id),
        station=optional_string(
            pick_record_value(record, STRING_ID_ALIASES["station"])
        ),
        signer=optional_string(pick_record_value(record, STRING_ID_ALIASES["signer"])),
        cluster_ids=cluster_ids,
        review_ids=review_ids,
        issued_at=optional_string(
            pick_record_value(record, STRING_ID_ALIASES["issued_at"])
        ),
        signature=optional_string(
            pick_record_value(record, STRING_ID_ALIASES["signature"])
        ),
        metadata={
            key: value
            for key, value in record.items()
            if key
            not in set().union(*(set(names) for names in STRING_ID_ALIASES.values()))
        },
        source_file=source_file,
    )


def re_split(value: str) -> List[str]:
    import re

    return [part for part in re.split(r"[,;，、\s]+", value) if part]


def optional_string(value: Any) -> Optional[str]:
    return None if value is None else str(value)


def load_reviews(
    path: Union[str, pathlib.Path, Sequence[ReviewRow], Sequence[Mapping[str, Any]]],
) -> List[ReviewRow]:
    if isinstance(path, Sequence) and not isinstance(path, (str, bytes)):
        reviews = []
        for item in path:
            if isinstance(item, ReviewRow):
                reviews.append(item)
            elif isinstance(item, Mapping):
                reviews.append(review_from_record(item))
            else:
                raise ReadonlyCatalogError("Unsupported review input")
        return reviews
    source = pathlib.Path(path)
    return [
        review_from_record(record, str(source)) for record in _read_json_records(source)
    ]


def load_tickets(
    path: Union[str, pathlib.Path, Sequence[SignedTicket], Sequence[Mapping[str, Any]]],
) -> List[SignedTicket]:
    if isinstance(path, Sequence) and not isinstance(path, (str, bytes)):
        tickets = []
        for item in path:
            if isinstance(item, SignedTicket):
                tickets.append(item)
            elif isinstance(item, Mapping):
                tickets.append(ticket_from_record(item))
            else:
                raise ReadonlyCatalogError("Unsupported ticket input")
        return tickets
    source = pathlib.Path(path)
    return [
        ticket_from_record(record, str(source)) for record in _read_json_records(source)
    ]


def partition_review_versions(
    reviews: Sequence[ReviewRow],
) -> Tuple[List[ReviewRow], List[ReviewRow]]:
    selected_order: List[str] = []
    latest: Dict[str, ReviewRow] = {}
    superseded: List[ReviewRow] = []
    for review in reviews:
        if review.row_id not in latest:
            selected_order.append(review.row_id)
            latest[review.row_id] = review
            continue
        previous = latest[review.row_id]
        if review.revision >= previous.revision:
            superseded.append(previous)
            latest[review.row_id] = review
        else:
            superseded.append(review)
    return [latest[row_id] for row_id in selected_order], superseded


def reviews_from_tickets(tickets: Sequence[SignedTicket]) -> List[ReviewRow]:
    embedded: List[ReviewRow] = []
    for ticket in tickets:
        raw_reviews = (
            ticket.metadata.get("reviews") or ticket.metadata.get("复核单") or []
        )
        if not isinstance(raw_reviews, Sequence) or isinstance(
            raw_reviews, (str, bytes, Mapping)
        ):
            continue
        for record in raw_reviews:
            if isinstance(record, ReviewRow):
                review = record
            elif isinstance(record, Mapping):
                review = review_from_record(record, ticket.source_file)
            else:
                continue
            if review.ticket_id is None:
                review = dataclasses.replace(review, ticket_id=ticket.ticket_id)
            embedded.append(review)
    return embedded


def attach_ticket_authorizations(
    reviews: Sequence[ReviewRow], tickets: Sequence[SignedTicket]
) -> List[ReviewRow]:
    tickets_by_id = {ticket.ticket_id: ticket for ticket in tickets}
    resolved: List[ReviewRow] = []
    for review in reviews:
        allowed = set(review.allowed_cluster_ids)
        ticket = tickets_by_id.get(review.ticket_id or "")
        if ticket is not None:
            allowed.update(ticket.cluster_ids)
        if review.expected_cluster_id is not None:
            allowed.add(review.expected_cluster_id)
        resolved.append(
            dataclasses.replace(review, allowed_cluster_ids=tuple(sorted(allowed)))
        )
    return resolved


def merge_ticket_sets(
    existing: Sequence[SignedTicket], incoming: Sequence[SignedTicket]
) -> List[SignedTicket]:
    merged = {ticket.ticket_id: ticket for ticket in existing}
    order = [ticket.ticket_id for ticket in existing]
    for ticket in incoming:
        if ticket.ticket_id not in merged:
            order.append(ticket.ticket_id)
        merged[ticket.ticket_id] = ticket
    return [merged[ticket_id] for ticket_id in order]


def find_state_file(directory: pathlib.Path) -> Optional[pathlib.Path]:
    manifest_path = directory / MANIFEST_NAME
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            state_name = manifest.get("state_file")
            if state_name:
                candidate = directory / str(state_name)
                if candidate.is_file():
                    return candidate
        except (json.JSONDecodeError, OSError):
            pass
    preferred_names = (
        STATE_NAME,
        "drain3_state.bin",
        "drain_state.bin",
        "state.json",
        "drain3_state.json",
        "snapshot.json",
        "snapshot.bin",
        "drain3.bin",
    )
    for name in preferred_names:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    candidates = [
        path
        for path in directory.iterdir()
        if path.is_file() and path.suffix.lower() in {".bin", ".json", ".gz", ".zlib"}
    ]
    candidates.sort(key=lambda item: item.stat().st_size, reverse=True)
    return candidates[0] if candidates else None


def deserialize_drain_state(data: bytes) -> Drain:
    candidates: List[bytes] = [data]
    try:
        decoded = base64.b64decode(data, validate=True)
        candidates.append(decoded)
    except (ValueError, base64.binascii.Error):
        pass
    try:
        candidates.append(zlib.decompress(data))
    except zlib.error:
        pass
    try:
        import gzip

        candidates.append(gzip.decompress(data))
    except (OSError, EOFError, zlib.error):
        pass

    errors: List[str] = []
    for candidate in candidates:
        for payload in (candidate, _safe_zlib_decompress(candidate)):
            if payload is None:
                continue
            try:
                loaded = jsonpickle.loads(payload, keys=True)
            except Exception as exc:  # jsonpickle raises several exception types
                errors.append(f"{type(exc).__name__}: {exc}")
                continue
            if hasattr(loaded, "root_node") and hasattr(loaded, "id_to_cluster"):
                return loaded
    raise ReadonlyCatalogError(
        "Unable to reopen Drain state; tried JSON, base64-zlib and gzip"
    )


def _safe_zlib_decompress(data: bytes) -> Optional[bytes]:
    try:
        return zlib.decompress(data)
    except zlib.error:
        return None


def load_drain_source(
    source: Union[str, pathlib.Path, Drain],
) -> Tuple[Drain, Optional[pathlib.Path], bytes]:
    if isinstance(source, Drain):
        raw = jsonpickle.dumps(source, keys=True).encode("utf-8")
        return source, None, raw
    source_path = pathlib.Path(source)
    if source_path.is_dir():
        state_path = find_state_file(source_path)
        if state_path is None:
            raise ReadonlyCatalogError(
                f"No Drain state file found in directory: {source_path}"
            )
    elif source_path.is_file():
        state_path = source_path
    else:
        raise ReadonlyCatalogError(f"Drain source does not exist: {source_path}")
    raw = state_path.read_bytes()
    drain = deserialize_drain_state(raw)
    return drain, state_path, raw


def load_configuration(
    config_path: Optional[Union[str, pathlib.Path]] = None,
    source_state_path: Optional[pathlib.Path] = None,
) -> Tuple[TemplateMinerConfig, Optional[pathlib.Path]]:
    if config_path is not None:
        ini_path = pathlib.Path(config_path)
        if not ini_path.is_file():
            raise ReadonlyCatalogError(f"Configuration file does not exist: {ini_path}")
        config = TemplateMinerConfig()
        config.load(str(ini_path))
        return config, ini_path
    search_paths: List[pathlib.Path] = []
    if source_state_path is not None:
        search_paths.append(source_state_path.parent / CONFIG_INI_NAME)
    search_paths.extend(
        [pathlib.Path.cwd() / CONFIG_INI_NAME, pathlib.Path(CONFIG_INI_NAME)]
    )
    for ini_path in search_paths:
        if ini_path.is_file():
            config = TemplateMinerConfig()
            config.load(str(ini_path))
            return config, ini_path
    return TemplateMinerConfig(), None


def config_to_json(config: TemplateMinerConfig) -> Dict[str, Any]:
    masking = []
    for instruction in config.masking_instructions:
        pattern = getattr(instruction, "pattern", None)
        if pattern is None and hasattr(instruction, "regex"):
            pattern = instruction.regex.pattern
        masking.append({"regex_pattern": pattern, "mask_with": instruction.mask_with})
    return {
        "engine": config.engine,
        "profiling_enabled": config.profiling_enabled,
        "profiling_report_sec": config.profiling_report_sec,
        "snapshot_interval_minutes": config.snapshot_interval_minutes,
        "snapshot_compress_state": config.snapshot_compress_state,
        "drain_extra_delimiters": list(config.drain_extra_delimiters),
        "drain_sim_th": config.drain_sim_th,
        "drain_depth": config.drain_depth,
        "drain_max_children": config.drain_max_children,
        "drain_max_clusters": config.drain_max_clusters,
        "mask_prefix": config.mask_prefix,
        "mask_suffix": config.mask_suffix,
        "parameter_extraction_cache_capacity": config.parameter_extraction_cache_capacity,
        "parametrize_numeric_tokens": config.parametrize_numeric_tokens,
        "masking": masking,
    }


def config_from_json(payload: Mapping[str, Any]) -> TemplateMinerConfig:
    config = TemplateMinerConfig()
    for field in (
        "engine",
        "profiling_enabled",
        "profiling_report_sec",
        "snapshot_interval_minutes",
        "snapshot_compress_state",
        "drain_sim_th",
        "drain_depth",
        "drain_max_children",
        "drain_max_clusters",
        "mask_prefix",
        "mask_suffix",
        "parameter_extraction_cache_capacity",
        "parametrize_numeric_tokens",
    ):
        if field in payload and payload[field] is not None:
            setattr(config, field, payload[field])
    if "drain_extra_delimiters" in payload:
        config.drain_extra_delimiters = list(payload["drain_extra_delimiters"])
    instructions = []
    for item in payload.get("masking", []):
        instructions.append(
            MaskingInstruction(item["regex_pattern"], item["mask_with"])
        )
    config.masking_instructions = instructions
    return config


def config_to_ini(config: TemplateMinerConfig) -> str:
    payload = config_to_json(config)
    lines = ["[DRAIN]"]
    lines.append(f"engine = {config.engine}")
    lines.append(f"sim_th = {config.drain_sim_th}")
    lines.append(f"depth = {config.drain_depth}")
    lines.append(f"max_children = {config.drain_max_children}")
    if config.drain_max_clusters is not None:
        lines.append(f"max_clusters = {config.drain_max_clusters}")
    lines.append(
        f"extra_delimiters = {json.dumps(list(config.drain_extra_delimiters), ensure_ascii=False)}"
    )
    lines.append(
        f"parametrize_numeric_tokens = {str(config.parametrize_numeric_tokens).lower()}"
    )
    lines.append("")
    lines.append("[MASKING]")
    lines.append(
        f"masking = {json.dumps(payload['masking'], ensure_ascii=False, indent=2)}"
    )
    lines.append(f"mask_prefix = {config.mask_prefix}")
    lines.append(f"mask_suffix = {config.mask_suffix}")
    lines.append(
        f"parameter_extraction_cache_capacity = {config.parameter_extraction_cache_capacity}"
    )
    lines.append("")
    lines.append("[SNAPSHOT]")
    lines.append(f"snapshot_interval_minutes = {config.snapshot_interval_minutes}")
    lines.append(f"compress_state = {str(config.snapshot_compress_state).lower()}")
    lines.append("")
    lines.append("[PROFILING]")
    lines.append(f"enabled = {str(config.profiling_enabled).lower()}")
    lines.append(f"report_sec = {config.profiling_report_sec}")
    return "\n".join(lines) + "\n"


def load_catalog_config(catalog_dir: Union[str, pathlib.Path]) -> TemplateMinerConfig:
    directory = pathlib.Path(catalog_dir)
    ini_path = directory / CONFIG_INI_NAME
    if ini_path.is_file():
        config = TemplateMinerConfig()
        config.load(str(ini_path))
        return config
    json_path = directory / CONFIG_JSON_NAME
    if json_path.is_file():
        return config_from_json(json.loads(json_path.read_text(encoding="utf-8")))
    return TemplateMinerConfig()


class ReceiptLedger:
    def __init__(self, path: Union[str, pathlib.Path]):
        self.path = pathlib.Path(path)
        self.records: List[Dict[str, Any]] = []
        if self.path.exists():
            self.records = read_receipt_records(self.path)

    @property
    def tail_hash(self) -> str:
        return self.records[-1]["record_sha256"] if self.records else "0" * 64

    def append(
        self,
        event: str,
        payload: Optional[Mapping[str, Any]] = None,
        catalog_id: Optional[str] = None,
        actor: str = "drain3-readonly-catalog",
    ) -> Dict[str, Any]:
        record: Dict[str, Any] = {
            "seq": len(self.records) + 1,
            "event": event,
            "ts": utc_now_iso(),
            "actor": actor,
            "catalog_id": catalog_id,
            "payload": dict(payload or {}),
            "prev_sha256": self.tail_hash,
        }
        record["record_sha256"] = canonical_hash(
            {key: value for key, value in record.items() if key != "record_sha256"}
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        self.records.append(record)
        return record


def read_receipt_records(path: Union[str, pathlib.Path]) -> List[Dict[str, Any]]:
    records = []
    for line_number, line in enumerate(
        pathlib.Path(path).read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ReadonlyCatalogError(
                f"Invalid receipt line {line_number} in {path}: {exc}"
            ) from exc
        records.append(record)
    return records


def verify_receipts(
    path: Union[str, pathlib.Path],
) -> Tuple[bool, List[Dict[str, Any]], List[str]]:
    receipt_path = pathlib.Path(path)
    if not receipt_path.is_file():
        return False, [], [f"Receipt ledger does not exist: {receipt_path}"]
    errors: List[str] = []
    records = read_receipt_records(receipt_path)
    previous_hash = "0" * 64
    for expected_seq, record in enumerate(records, start=1):
        if record.get("seq") != expected_seq:
            errors.append(
                f"Receipt sequence gap at line {expected_seq}: got {record.get('seq')}"
            )
        if record.get("prev_sha256") != previous_hash:
            errors.append(f"Receipt chain broken at seq {expected_seq}")
        stored_hash = record.get("record_sha256")
        computed_hash = canonical_hash(
            {key: value for key, value in record.items() if key != "record_sha256"}
        )
        if stored_hash != computed_hash:
            errors.append(f"Receipt hash mismatch at seq {expected_seq}")
        previous_hash = stored_hash or ""
    return not errors, records, errors


def serialize_drain_state(drain: Drain, compress: bool) -> bytes:
    raw = jsonpickle.dumps(drain, keys=True).encode("utf-8")
    if compress:
        return base64.b64encode(zlib.compress(raw, level=9))
    return raw


def evaluate_reviews(
    drain: Drain,
    reviews: Sequence[ReviewRow],
    config: Optional[TemplateMinerConfig] = None,
    strategies: Sequence[str] = ("never", "fallback", "always"),
) -> List[Dict[str, Any]]:
    effective_config = config or TemplateMinerConfig()
    masker = LogMasker(
        effective_config.masking_instructions,
        effective_config.mask_prefix,
        effective_config.mask_suffix,
    )
    selected_strategies = tuple(strategies) if strategies else ("__requested__",)
    reports: List[Dict[str, Any]] = []
    for review in reviews:
        masked_message = masker.mask(review.message)
        row_outcomes: Dict[str, MatchOutcome] = {}
        for strategy in selected_strategies:
            actual_strategy = (
                review.strategy if strategy == "__requested__" else strategy
            )
            cluster = drain.match(masked_message, actual_strategy)
            cluster_id = cluster.cluster_id if cluster is not None else None
            allowed = cluster_id is not None and cluster_id in set(
                review.authorization_ids
            )
            expected_ok = (
                None
                if review.expected_cluster_id is None
                else cluster_id == review.expected_cluster_id
            )
            row_outcomes[actual_strategy] = MatchOutcome(
                row_id=review.row_id,
                strategy=actual_strategy,
                cluster_id=cluster_id,
                template=cluster.get_template() if cluster is not None else None,
                allowed=allowed,
                expected_ok=expected_ok,
            )
        requested = row_outcomes[review.strategy]
        reports.append(
            {
                "row_id": review.row_id,
                "review": review.to_dict(),
                "masked_message": masked_message,
                "requested_strategy": review.strategy,
                "requested_outcome": requested.to_dict(),
                "outcomes": {
                    strategy: outcome.to_dict()
                    for strategy, outcome in row_outcomes.items()
                },
            }
        )
    return reports


def evaluation_passed(
    reports: Sequence[Mapping[str, Any]], strict_expected: bool = True
) -> bool:
    for report in reports:
        for outcome in report.get("outcomes", {}).values():
            if not outcome.get("allowed"):
                return False
            if strict_expected and outcome.get("expected_ok") is False:
                return False
    return True


def build_drain_subset(
    source: Drain, cluster_ids: Iterable[int], depth_override: Optional[int] = None
) -> Tuple[Drain, List[int], List[int]]:
    requested_ids = []
    seen = set()
    for cluster_id in cluster_ids:
        if cluster_id not in seen:
            requested_ids.append(int(cluster_id))
            seen.add(cluster_id)
    present_ids = [
        cluster_id
        for cluster_id in sorted(requested_ids)
        if source.id_to_cluster.get(cluster_id) is not None
    ]
    missing_ids = [
        cluster_id for cluster_id in requested_ids if cluster_id not in set(present_ids)
    ]
    drain_class = type(source)
    catalog = drain_class(
        depth=depth_override or source.log_cluster_depth,
        sim_th=source.sim_th,
        max_children=source.max_children,
        extra_delimiters=list(source.extra_delimiters),
        param_str=source.param_str,
        parametrize_numeric_tokens=source.parametrize_numeric_tokens,
    )
    catalog.clusters_counter = source.clusters_counter
    catalog.id_to_cluster = {
        cluster_id: source.id_to_cluster.get(cluster_id) for cluster_id in present_ids
    }
    for cluster_id in present_ids:
        catalog.add_seq_to_prefix_tree(
            catalog.root_node, catalog.id_to_cluster[cluster_id]
        )
    return catalog, present_ids, missing_ids


def trace_drain_tree_terminal(
    drain: Drain, tokens: Sequence[str]
) -> Tuple[Optional[Node], List[str], str, Optional[str]]:
    length_root = drain.root_node.key_to_child_node.get(str(len(tokens)))
    if length_root is None:
        return None, [str(len(tokens))], "missing_length", None
    if len(tokens) == 0:
        return length_root, ["0"], "ok", None
    node = length_root
    depth = 1
    path = [str(len(tokens))]
    for token in tokens:
        if depth >= drain.max_node_depth or depth == len(tokens):
            break
        child = node.key_to_child_node.get(token)
        used_key = token
        if child is None:
            child = node.key_to_child_node.get(drain.param_str)
            used_key = drain.param_str
        path.append(used_key)
        if child is None:
            return node, path, "missing_prefix_child", token
        node = child
        depth += 1
    return node, path, "ok", None


def perfect_allowed_candidates(
    drain: Drain, tokens: Sequence[str], allowed_ids: Sequence[int]
) -> List[Tuple[int, int]]:
    allowed = set(allowed_ids)
    candidates = []
    for cluster_id, cluster in drain.id_to_cluster.items():
        if cluster is None or cluster_id not in allowed:
            continue
        template_tokens = cluster.log_template_tokens
        if len(template_tokens) != len(tokens):
            continue
        similarity, param_count = drain.get_seq_distance(template_tokens, tokens, True)
        if similarity >= 1.0:
            candidates.append((cluster_id, param_count))
    return sorted(candidates, key=lambda item: (-item[1], item[0]))


def align_drain_tree(
    drain: Drain,
    reviews: Sequence[ReviewRow],
    config: TemplateMinerConfig,
    max_passes: int = 3,
) -> List[Dict[str, Any]]:
    if not isinstance(drain, Drain):
        return []
    masker = LogMasker(
        config.masking_instructions, config.mask_prefix, config.mask_suffix
    )
    actions: List[Dict[str, Any]] = []
    archive_nodes: Dict[int, Node] = {}
    archived_ids: Set[int] = set()

    def archive_node_for(length_root: Node) -> Node:
        key = "\0drc-archive"
        node = length_root.key_to_child_node.get(key)
        if node is None:
            node = Node()
            length_root.key_to_child_node[key] = node
        archive_nodes[id(length_root)] = node
        return node

    for _pass in range(max_passes):
        changed = False
        for review in reviews:
            tokens = drain.get_content_as_tokens(masker.mask(review.message))
            terminal, path, status, missing_token = trace_drain_tree_terminal(
                drain, tokens
            )
            if status == "missing_length" or terminal is None:
                continue
            if status == "missing_prefix_child" and missing_token is not None:
                child = Node()
                terminal.key_to_child_node[missing_token] = child
                terminal = child
                path.append(missing_token)
                actions.append(
                    {"row_id": review.row_id, "action": "create_route", "path": path}
                )
                changed = True
            preferred = review.expected_cluster_id
            if (
                preferred is None
                or preferred not in set(review.authorization_ids)
                or drain.id_to_cluster.get(preferred) is None
            ):
                candidates = perfect_allowed_candidates(
                    drain, tokens, review.authorization_ids
                )
                preferred = candidates[0][0] if candidates else None
            for _repair_step in range(12):
                winner = drain.fast_match(list(terminal.cluster_ids), tokens, 1.0, True)
                winner_id = winner.cluster_id if winner is not None else None
                acceptable = winner_id is not None and winner_id in set(
                    review.authorization_ids
                )
                exact = (
                    review.expected_cluster_id is None
                    or winner_id == review.expected_cluster_id
                )
                if acceptable and exact:
                    break
                if (
                    preferred is not None
                    and drain.id_to_cluster.get(preferred) is not None
                ):
                    if preferred not in terminal.cluster_ids:
                        terminal.cluster_ids = list(terminal.cluster_ids) + [preferred]
                        actions.append(
                            {
                                "row_id": review.row_id,
                                "action": "add_route_candidate",
                                "cluster_id": preferred,
                                "path": path,
                            }
                        )
                        changed = True
                if winner_id is not None and (
                    not acceptable or review.expected_cluster_id is not None
                ):
                    current_ids = list(terminal.cluster_ids)
                    if winner_id in current_ids:
                        current_ids.remove(winner_id)
                        terminal.cluster_ids = current_ids
                        length_root = drain.root_node.key_to_child_node.get(
                            str(len(tokens))
                        )
                        if length_root is not None:
                            archive = archive_node_for(length_root)
                            if (
                                winner_id not in archive.cluster_ids
                                and winner_id not in archived_ids
                            ):
                                archive.cluster_ids = list(archive.cluster_ids) + [
                                    winner_id
                                ]
                                archived_ids.add(winner_id)
                        actions.append(
                            {
                                "row_id": review.row_id,
                                "action": "remove_tree_candidate",
                                "cluster_id": winner_id,
                                "path": path,
                            }
                        )
                        changed = True
                elif preferred is None:
                    break
            final_winner = drain.fast_match(
                list(terminal.cluster_ids), tokens, 1.0, True
            )
            final_id = final_winner.cluster_id if final_winner is not None else None
            if (
                final_id is None
                or final_id not in set(review.authorization_ids)
                or (
                    review.expected_cluster_id is not None
                    and final_id != review.expected_cluster_id
                )
            ):
                actions.append(
                    {
                        "row_id": review.row_id,
                        "action": "unresolved_tree_route",
                        "terminal_ids": list(terminal.cluster_ids),
                        "winner_id": final_id,
                    }
                )
        if not changed:
            break
    return actions


def review_constraint_fingerprint(review: ReviewRow) -> Dict[str, Any]:
    return {
        "row_id": review.row_id,
        "revision": review.revision,
        "strategy": review.strategy,
        "ticket_id": review.ticket_id,
        "station": review.station,
        "allowed_cluster_ids": list(review.allowed_cluster_ids),
        "expected_cluster_id": review.expected_cluster_id,
        "message_sha256": sha256_bytes(review.message.encode("utf-8")),
    }


def build_conflict_items(
    reports: Sequence[Mapping[str, Any]], tickets: Sequence[SignedTicket]
) -> List[Dict[str, Any]]:
    ticket_by_id = {ticket.ticket_id: ticket for ticket in tickets}
    conflicts: List[Dict[str, Any]] = []
    for report in reports:
        failed_outcomes = {
            strategy: outcome
            for strategy, outcome in report.get("outcomes", {}).items()
            if not outcome.get("allowed") or outcome.get("expected_ok") is False
        }
        if not failed_outcomes:
            continue
        review = report["review"]
        reasons = []
        if all(not outcome.get("allowed") for outcome in failed_outcomes.values()):
            reasons.append("no_licensed_cluster_returned")
        if any(
            outcome.get("allowed") and outcome.get("expected_ok") is False
            for outcome in failed_outcomes.values()
        ):
            reasons.append("expected_licensed_cluster_not_selected")
        conflicts.append(
            {
                "row_id": report.get("row_id"),
                "ticket_id": review.get("ticket_id"),
                "station": review.get("station"),
                "message_sha256": sha256_bytes(
                    str(review.get("message", "")).encode("utf-8")
                ),
                "strategies": sorted(failed_outcomes.keys()),
                "allowed_cluster_ids": review.get("allowed_cluster_ids", []),
                "expected_cluster_id": review.get("expected_cluster_id"),
                "outcomes": failed_outcomes,
                "reason": "+".join(reasons) or "constraint_not_satisfied",
                "ticket_station": ticket_by_id.get(
                    review.get("ticket_id") or ""
                ).station
                if review.get("ticket_id") in ticket_by_id
                else None,
            }
        )
    return conflicts


def detect_authorization_overlaps(reviews: Sequence[ReviewRow]) -> List[Dict[str, Any]]:
    groups: Dict[str, List[ReviewRow]] = defaultdict(list)
    for review in reviews:
        key = sha256_bytes(review.message.encode("utf-8"))
        groups[key].append(review)
    conflicts = []
    for message_hash, group in groups.items():
        if len({review.row_id for review in group}) < 2:
            continue
        intersections = []
        for review in group:
            ids = set(review.authorization_ids)
            if ids:
                intersections.append(ids)
        if intersections and not set.intersection(*intersections):
            conflicts.append(
                {
                    "reason": "disjoint_authorization_for_same_original_line",
                    "message_sha256": message_hash,
                    "rows": [
                        {
                            "row_id": review.row_id,
                            "ticket_id": review.ticket_id,
                            "allowed_cluster_ids": list(review.allowed_cluster_ids),
                            "expected_cluster_id": review.expected_cluster_id,
                        }
                        for review in group
                    ],
                }
            )
    return conflicts


def assemble_catalog(
    source: Drain,
    reviews: Sequence[ReviewRow],
    tickets: Sequence[SignedTicket],
    config: TemplateMinerConfig,
    check_strategies: Sequence[str],
    strict_expected: bool,
    disable_cluster_ids: Sequence[int] = (),
    align_tree: bool = True,
) -> Dict[str, Any]:
    resolved_reviews = attach_ticket_authorizations(reviews, tickets)
    disabled = set(int(cluster_id) for cluster_id in disable_cluster_ids)
    authorized: Set[int] = set()
    for ticket in tickets:
        authorized.update(ticket.cluster_ids)
    for review in resolved_reviews:
        authorized.update(review.authorization_ids)
    authorized.difference_update(disabled)

    catalog, present_ids, missing_ids = build_drain_subset(source, authorized)
    effective_strategies = tuple(check_strategies) if check_strategies else ()
    reports = evaluate_reviews(catalog, resolved_reviews, config, effective_strategies)
    alignment_actions: List[Dict[str, Any]] = []
    if align_tree:
        alignment_actions = align_drain_tree(catalog, resolved_reviews, config)
        reports = evaluate_reviews(
            catalog, resolved_reviews, config, effective_strategies
        )

    passed = evaluation_passed(reports, strict_expected=strict_expected)
    conflicts = build_conflict_items(reports, tickets)
    overlaps = detect_authorization_overlaps(resolved_reviews)
    if overlaps:
        conflicts.extend(overlaps)
        passed = False
    return {
        "drain": catalog,
        "reviews": list(reviews),
        "evaluation_reviews": resolved_reviews,
        "present_cluster_ids": present_ids,
        "missing_cluster_ids": missing_ids,
        "reports": reports,
        "alignment_actions": alignment_actions,
        "passed": passed,
        "conflicts": conflicts,
    }


def write_jsonl(
    path: Union[str, pathlib.Path],
    records: Sequence[Mapping[str, Any]],
    mode: Optional[int] = None,
) -> None:
    data = "".join(
        json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        for record in records
    ).encode("utf-8")
    atomic_write_bytes(path, data, mode=mode)


def write_markdown_conflict_report(
    path: pathlib.Path, report: Mapping[str, Any]
) -> None:
    lines = ["# Drain 只读目录合并冲突", ""]
    lines.append(f"生成时间：{report.get('generated_at')}")
    lines.append(f"共同目录：{'通过' if report.get('ok') else '未通过'}")
    lines.append("")
    lines.append("## 可各自通过但不能合并的签单")
    for ticket in report.get("tickets", []):
        status = "通过" if ticket.get("individual_ok") else "未通过"
        lines.append(
            f"- `{ticket.get('ticket_id')}`（{ticket.get('station') or '未知站点'}）：{status}；"
            f"目录 `{ticket.get('catalog_path') or ''}`；簇 {ticket.get('cluster_count', 0)} 个"
        )
    lines.append("")
    lines.append("## 冲突复核行")
    for conflict in report.get("conflicts", []):
        if conflict.get("reason") == "disjoint_authorization_for_same_original_line":
            lines.append(
                f"- 原行哈希 `{conflict.get('message_sha256')}`：授权集合无交集"
            )
            for row in conflict.get("rows", []):
                lines.append(
                    f"  - `{row.get('row_id')}` / `{row.get('ticket_id')}`：{row.get('allowed_cluster_ids')}"
                )
        else:
            lines.append(
                f"- 行 `{conflict.get('row_id')}` / 签单 `{conflict.get('ticket_id')}`："
                f"{conflict.get('reason')}；允许簇 {conflict.get('allowed_cluster_ids')}"
            )
            for strategy, outcome in conflict.get("outcomes", {}).items():
                lines.append(
                    f"  - {strategy}: cluster={outcome.get('cluster_id')} "
                    f"allowed={outcome.get('allowed')} template={outcome.get('template')}"
                )
    atomic_write_bytes(path, ("\n".join(lines) + "\n").encode("utf-8"), mode=0o444)


def verify_state_file(
    state_path: pathlib.Path,
    config: TemplateMinerConfig,
    reviews: Sequence[ReviewRow],
    check_strategies: Sequence[str],
) -> Dict[str, Any]:
    from drain3.file_persistence import FilePersistence
    from drain3.template_miner import TemplateMiner

    persistence = FilePersistence(str(state_path))
    miner = TemplateMiner(persistence_handler=persistence, config=config)
    strategies = (
        tuple(check_strategies) if check_strategies else ("never", "fallback", "always")
    )
    reports = evaluate_reviews(miner.drain, reviews, config, strategies)
    passed = evaluation_passed(reports, strict_expected=True)
    return {
        "passed": passed,
        "reports": reports,
        "cluster_count": len(miner.drain.clusters),
    }


def persist_catalog(
    output: Union[str, pathlib.Path],
    assembled: Mapping[str, Any],
    tickets: Sequence[SignedTicket],
    config: TemplateMinerConfig,
    config_source_path: Optional[pathlib.Path],
    source_info: Mapping[str, Any],
    check_strategies: Sequence[str],
    strict_expected: bool,
    compress_state: bool,
    catalog_revision: int = 1,
    parent_catalog_id: Optional[str] = None,
    parent_receipts_path: Optional[pathlib.Path] = None,
    reuse_state_path: Optional[pathlib.Path] = None,
    readonly: bool = True,
    superseded_reviews: Sequence[ReviewRow] = (),
) -> CatalogBuildResult:
    output_path = pathlib.Path(output)
    output_path.mkdir(parents=True, exist_ok=True)
    ledger = ReceiptLedger(output_path / LEDGER_NAME)
    reviews = assembled["reviews"]
    drain = assembled["drain"]
    state_bytes = serialize_drain_state(drain, compress_state)
    state_sha = sha256_bytes(state_bytes)
    constraint_fingerprints = [
        review_constraint_fingerprint(review) for review in reviews
    ]
    catalog_id = (
        "drc-"
        + canonical_hash(
            {
                "format": CATALOG_FORMAT,
                "format_version": CATALOG_FORMAT_VERSION,
                "state_sha256": state_sha,
                "cluster_ids": assembled["present_cluster_ids"],
                "review_constraints": constraint_fingerprints,
                "tickets": [ticket.to_dict() for ticket in tickets],
                "catalog_revision": catalog_revision,
                "parent_catalog_id": parent_catalog_id,
            }
        )[:24]
    )

    ledger.append(
        "catalog_build_started",
        {
            "catalog_id": catalog_id,
            "catalog_revision": catalog_revision,
            "parent_catalog_id": parent_catalog_id,
            "source": dict(source_info),
            "review_count": len(reviews),
            "ticket_count": len(tickets),
            "cluster_count": len(assembled["present_cluster_ids"]),
            "check_strategies": list(check_strategies),
            "strict_expected": strict_expected,
        },
        catalog_id=catalog_id,
    )

    state_path = output_path / STATE_NAME
    reused_state = False
    if reuse_state_path is not None and reuse_state_path.is_file():
        old_state_hash = sha256_file(reuse_state_path)
        if old_state_hash == state_sha:
            hardlink_or_copy(reuse_state_path, state_path)
            os.chmod(state_path, 0o444)
            reused_state = True
    if not reused_state:
        atomic_write_bytes(state_path, state_bytes, mode=0o444)
    state_alias_path = output_path / STATE_ALIAS_NAME
    if STATE_ALIAS_NAME != STATE_NAME and not state_alias_path.exists():
        hardlink_or_copy(state_path, state_alias_path)
        os.chmod(state_alias_path, 0o444)
    ledger.append(
        "state_saved",
        {
            "state_file": STATE_NAME,
            "state_alias": STATE_ALIAS_NAME,
            "state_sha256": state_sha,
            "state_bytes": len(state_bytes),
            "encoding": "base64-zlib-jsonpickle"
            if compress_state
            else "jsonpickle-json",
            "reused_hardlink": reused_state,
            "cluster_count": len(assembled["present_cluster_ids"]),
        },
        catalog_id=catalog_id,
    )

    effective_records = [review.to_dict() for review in reviews]
    write_jsonl(output_path / EFFECTIVE_REVIEWS_NAME, effective_records, mode=0o444)
    superseded_records = [review.to_dict() for review in superseded_reviews]
    write_jsonl(output_path / SUPERSEDED_REVIEWS_NAME, superseded_records, mode=0o444)
    atomic_write_bytes(
        output_path / TICKETS_NAME,
        canonical_json([ticket.to_dict() for ticket in tickets] if tickets else []),
        mode=0o444,
    )

    config_sha = None
    config_name = CONFIG_INI_NAME
    config_bytes = config_to_ini(config).encode("utf-8")
    atomic_write_bytes(output_path / CONFIG_INI_NAME, config_bytes, mode=0o444)
    config_sha = sha256_bytes(config_bytes)
    config_json_bytes = canonical_json(config_to_json(config))
    atomic_write_bytes(output_path / CONFIG_JSON_NAME, config_json_bytes, mode=0o444)

    if parent_receipts_path is not None and parent_receipts_path.is_file():
        hardlink_or_copy(parent_receipts_path, output_path / "parent-receipts.jsonl")
        os.chmod(output_path / "parent-receipts.jsonl", 0o444)

    reopened = verify_state_file(
        state_path, config, assembled["evaluation_reviews"], check_strategies
    )
    compact_row_results = [
        {
            "row_id": report["row_id"],
            "requested_strategy": report["requested_strategy"],
            "outcomes": {
                strategy: {
                    "cluster_id": outcome["cluster_id"],
                    "allowed": outcome["allowed"],
                    "expected_ok": outcome["expected_ok"],
                }
                for strategy, outcome in report["outcomes"].items()
            },
        }
        for report in reopened["reports"]
    ]
    verification_report = {
        "passed": bool(assembled["passed"] and reopened["passed"]),
        "built_passed": assembled["passed"],
        "reopened_passed": reopened["passed"],
        "checked_at": utc_now_iso(),
        "check_strategies": list(check_strategies),
        "strict_expected": strict_expected,
        "reopened_cluster_count": reopened["cluster_count"],
        "alignment_actions": assembled.get("alignment_actions", []),
        "missing_cluster_ids": assembled.get("missing_cluster_ids", []),
        "row_results": compact_row_results,
    }
    verification_bytes = canonical_json(verification_report)
    verification_sha = sha256_bytes(verification_bytes)
    atomic_write_bytes(
        output_path / "verification_report.json", verification_bytes, mode=0o444
    )
    result_verification = dict(verification_report)
    result_verification["reports"] = reopened["reports"]
    ledger.append(
        "reopen_verified",
        {
            "passed": verification_report["passed"],
            "reopened_cluster_count": reopened["cluster_count"],
            "verification_sha256": verification_sha,
            "alignment_action_count": len(assembled.get("alignment_actions", [])),
        },
        catalog_id=catalog_id,
    )

    receipts_ok, _, receipt_errors = verify_receipts(ledger.path)
    manifest = {
        "format": CATALOG_FORMAT,
        "format_version": CATALOG_FORMAT_VERSION,
        "catalog_id": catalog_id,
        "catalog_revision": catalog_revision,
        "parent_catalog_id": parent_catalog_id,
        "created_at": utc_now_iso(),
        "read_only": readonly,
        "state_file": STATE_NAME,
        "state_alias": STATE_ALIAS_NAME,
        "state_encoding": "base64-zlib-jsonpickle"
        if compress_state
        else "jsonpickle-json",
        "state_sha256": state_sha,
        "state_bytes": len(state_bytes),
        "source": dict(source_info),
        "config_file": config_name,
        "config_sha256": config_sha,
        "config_json": CONFIG_JSON_NAME,
        "cluster_count": len(assembled["present_cluster_ids"]),
        "cluster_ids": assembled["present_cluster_ids"],
        "disabled_cluster_ids": list(source_info.get("disabled_cluster_ids", [])),
        "review_count": len(reviews),
        "effective_reviews_file": EFFECTIVE_REVIEWS_NAME,
        "reviews_sha256": sha256_file(output_path / EFFECTIVE_REVIEWS_NAME),
        "ticket_count": len(tickets),
        "tickets_file": TICKETS_NAME,
        "tickets_sha256": sha256_file(output_path / TICKETS_NAME),
        "check_strategies": list(check_strategies),
        "strict_expected": strict_expected,
        "verification_passed": verification_report["passed"],
        "verification_report": "verification_report.json",
        "verification_sha256": verification_sha,
        "receipts": LEDGER_NAME,
        "receipt_chain_valid_before_commit": receipts_ok and not receipt_errors,
        "receipts_head_sha256": ledger.tail_hash,
    }
    manifest_canonical_sha = canonical_hash(manifest)
    manifest["manifest_canonical_sha256"] = manifest_canonical_sha
    atomic_write_bytes(
        output_path / MANIFEST_NAME, canonical_json(manifest), mode=0o444
    )

    signoffs_dir = output_path / "signoffs"
    signoffs_dir.mkdir(parents=True, exist_ok=True)
    signoff_records = []
    for ticket in tickets:
        signoff = {
            "signoff_id": "sign-"
            + canonical_hash(
                {
                    "catalog_id": catalog_id,
                    "ticket_id": ticket.ticket_id,
                    "state_sha256": state_sha,
                    "manifest_canonical_sha256": manifest_canonical_sha,
                }
            )[:16],
            "ticket_id": ticket.ticket_id,
            "station": ticket.station,
            "signer": ticket.signer,
            "catalog_id": catalog_id,
            "catalog_revision": catalog_revision,
            "parent_catalog_id": parent_catalog_id,
            "state_sha256": state_sha,
            "manifest_canonical_sha256": manifest_canonical_sha,
            "receipts_head_sha256": ledger.tail_hash,
            "signed_at": utc_now_iso(),
            "ticket_signature": ticket.signature,
        }
        signoff["signoff_sha256"] = canonical_hash(
            {key: value for key, value in signoff.items() if key != "signoff_sha256"}
        )
        safe_ticket = "".join(
            char if char.isalnum() or char in "._-" else "_"
            for char in ticket.ticket_id
        )
        signoff_path = signoffs_dir / f"{safe_ticket}.json"
        atomic_write_bytes(signoff_path, canonical_json(signoff), mode=0o444)
        signoff_records.append(
            {
                "ticket_id": ticket.ticket_id,
                "signoff_file": str(signoff_path.name),
                "signoff_sha256": signoff["signoff_sha256"],
            }
        )
    atomic_write_bytes(
        signoffs_dir / "INDEX.json",
        canonical_json({"signoffs": signoff_records, "catalog_id": catalog_id}),
        mode=0o444,
    )
    ledger.append(
        "signoffs_recorded", {"signoffs": signoff_records}, catalog_id=catalog_id
    )
    ledger.append(
        "catalog_committed",
        {
            "manifest_canonical_sha256": manifest_canonical_sha,
            "verification_passed": verification_report["passed"],
            "receipt_chain_valid": verify_receipts(ledger.path)[0],
        },
        catalog_id=catalog_id,
    )

    if readonly:
        for root, directories, files in os.walk(output_path):
            root_path = pathlib.Path(root)
            for directory_name in directories:
                os.chmod(root_path / directory_name, 0o555)
            for file_name in files:
                os.chmod(root_path / file_name, 0o444)
        os.chmod(output_path, 0o555)

    result = CatalogBuildResult(
        output=output_path,
        ok=verification_report["passed"],
        catalog_id=catalog_id,
        manifest=manifest,
        verification=result_verification,
        conflicts=[]
        if verification_report["passed"]
        else assembled.get("conflicts", []),
        tickets=list(tickets),
        reviews=list(reviews),
        receipts=list(ledger.records),
    )
    return result


def build_readonly_catalog(
    source: Union[str, pathlib.Path, Drain],
    output: Union[str, pathlib.Path],
    reviews: Union[
        None, str, pathlib.Path, Sequence[ReviewRow], Sequence[Mapping[str, Any]]
    ] = None,
    tickets: Union[
        None, str, pathlib.Path, Sequence[SignedTicket], Sequence[Mapping[str, Any]]
    ] = None,
    config: Optional[TemplateMinerConfig] = None,
    config_path: Optional[Union[str, pathlib.Path]] = None,
    check_strategies: Sequence[str] = ("never", "fallback", "always"),
    strict_expected: bool = True,
    compress_state: Optional[bool] = None,
    disable_cluster_ids: Sequence[int] = (),
    align_tree: bool = True,
    readonly: bool = True,
    force: bool = False,
    reuse_state_path: Optional[pathlib.Path] = None,
    parent_receipts_path: Optional[pathlib.Path] = None,
    catalog_revision: int = 1,
    parent_catalog_id: Optional[str] = None,
) -> CatalogBuildResult:
    output_path = pathlib.Path(output)
    if output_path.exists() and any(output_path.iterdir()) and not force:
        raise ReadonlyCatalogError(f"Output directory is not empty: {output_path}")
    if force and output_path.exists():
        shutil.rmtree(output_path)
    output_path.mkdir(parents=True, exist_ok=True)

    source_drain, source_state_path, source_raw = load_drain_source(source)
    effective_config, config_source_path = load_configuration(
        config_path, source_state_path
    )
    if config is not None:
        effective_config = config
        config_source_path = (
            config_path if config_path is not None else config_source_path
        )
    if compress_state is None:
        compress_state = effective_config.snapshot_compress_state
    compress_state = bool(compress_state)
    effective_config.snapshot_compress_state = compress_state

    review_rows: List[ReviewRow] = []
    ticket_rows: List[SignedTicket] = []
    if reviews is not None:
        review_rows.extend(load_reviews(reviews))
    if tickets is not None:
        ticket_rows.extend(load_tickets(tickets))
    review_rows.extend(reviews_from_tickets(ticket_rows))
    review_rows, superseded_rows = partition_review_versions(review_rows)

    source_info = {
        "source_path": str(source_state_path) if source_state_path else None,
        "source_sha256": sha256_bytes(source_raw),
        "source_bytes": len(source_raw),
        "source_cluster_count": len(source_drain.clusters),
        "disabled_cluster_ids": list(disable_cluster_ids),
    }

    assembled = assemble_catalog(
        source_drain,
        review_rows,
        ticket_rows,
        effective_config,
        check_strategies=check_strategies,
        strict_expected=strict_expected,
        disable_cluster_ids=disable_cluster_ids,
        align_tree=align_tree,
    )

    if assembled["passed"]:
        return persist_catalog(
            output_path,
            assembled,
            ticket_rows,
            effective_config,
            config_source_path,
            source_info,
            check_strategies,
            strict_expected,
            compress_state,
            catalog_revision=catalog_revision,
            parent_catalog_id=parent_catalog_id,
            parent_receipts_path=parent_receipts_path,
            reuse_state_path=reuse_state_path,
            readonly=readonly,
            superseded_reviews=superseded_rows,
        )

    ledger = ReceiptLedger(output_path / LEDGER_NAME)
    catalog_id = (
        "drc-conflict-"
        + canonical_hash(
            {
                "source_sha256": source_info["source_sha256"],
                "reviews": [review_constraint_fingerprint(row) for row in review_rows],
                "tickets": [ticket.to_dict() for ticket in ticket_rows],
            }
        )[:20]
    )
    ledger.append(
        "common_catalog_conflict",
        {"conflict_count": len(assembled["conflicts"])},
        catalog_id=catalog_id,
    )

    ticket_reports = []
    merge_ticket_dir = output_path / "tickets"
    for ticket in ticket_rows:
        ticket_reviews = [
            row
            for row in review_rows
            if row.ticket_id == ticket.ticket_id
            or (row.ticket_id is None and row.row_id in set(ticket.review_ids))
        ]
        ticket_assembled = assemble_catalog(
            source_drain,
            ticket_reviews,
            [ticket],
            effective_config,
            check_strategies=check_strategies,
            strict_expected=strict_expected,
            disable_cluster_ids=disable_cluster_ids,
            align_tree=align_tree,
        )
        ticket_dir = merge_ticket_dir / "".join(
            char if char.isalnum() or char in "._-" else "_"
            for char in ticket.ticket_id
        )
        try:
            ticket_result = persist_catalog(
                ticket_dir,
                ticket_assembled,
                [ticket],
                effective_config,
                config_source_path,
                source_info,
                check_strategies,
                strict_expected,
                compress_state,
                readonly=readonly,
            )
            individual_ok = ticket_result.ok
            catalog_path = str(ticket_dir)
            ticket_conflicts = ticket_result.conflicts
        except (
            Exception
        ) as exc:  # Individual ticket packaging is evidence even when it fails.
            individual_ok = False
            catalog_path = None
            ticket_conflicts = [{"reason": f"ticket_catalog_build_failed: {exc}"}]
        ticket_reports.append(
            {
                "ticket_id": ticket.ticket_id,
                "station": ticket.station,
                "signer": ticket.signer,
                "cluster_count": len(ticket.cluster_ids),
                "individual_ok": individual_ok,
                "catalog_path": catalog_path,
                "conflicts": ticket_conflicts,
            }
        )

    report = {
        "format": CATALOG_FORMAT,
        "generated_at": utc_now_iso(),
        "ok": False,
        "catalog_id": catalog_id,
        "source": source_info,
        "conflicts": assembled["conflicts"],
        "tickets": ticket_reports,
        "non_mergeable_ticket_ids": [
            item["ticket_id"] for item in ticket_reports if item["individual_ok"]
        ],
        "reason": "signed_tickets_pass_individually_but_common_catalog_constraints_fail",
    }
    atomic_write_bytes(
        output_path / MERGE_REPORT_NAME, canonical_json(report), mode=0o444
    )
    write_markdown_conflict_report(output_path / MERGE_MARKDOWN_NAME, report)
    ledger.append(
        "merge_report_written",
        {
            "report": MERGE_REPORT_NAME,
            "non_mergeable_ticket_ids": report["non_mergeable_ticket_ids"],
        },
        catalog_id=catalog_id,
    )
    return CatalogBuildResult(
        output=output_path,
        ok=False,
        catalog_id=catalog_id,
        manifest={},
        verification={"passed": False, "reports": assembled["reports"]},
        conflicts=assembled["conflicts"],
        tickets=ticket_rows,
        reviews=review_rows,
        receipts=list(ledger.records),
    )


def verify_catalog_directory(
    catalog_dir: Union[str, pathlib.Path],
    reviews_path: Union[None, str, pathlib.Path] = None,
    receipt_out: Union[None, str, pathlib.Path] = None,
) -> Dict[str, Any]:
    directory = pathlib.Path(catalog_dir)
    manifest_path = directory / MANIFEST_NAME
    if not manifest_path.is_file():
        raise ReadonlyCatalogError(f"Catalog manifest not found: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    receipt_ok, receipts, receipt_errors = verify_receipts(directory / LEDGER_NAME)
    state_path = directory / manifest.get("state_file", STATE_NAME)
    state_hash_ok = state_path.is_file() and sha256_file(state_path) == manifest.get(
        "state_sha256"
    )
    state_alias_path = directory / manifest.get("state_alias", STATE_ALIAS_NAME)
    state_alias_hash_ok = state_alias_path.is_file() and sha256_file(
        state_alias_path
    ) == manifest.get("state_sha256")
    manifest_canonical_sha = canonical_hash(
        {
            key: value
            for key, value in manifest.items()
            if key != "manifest_canonical_sha256"
        }
    )
    manifest_hash_ok = manifest_canonical_sha == manifest.get(
        "manifest_canonical_sha256"
    )
    config = load_catalog_config(directory)
    if reviews_path is not None:
        reviews = load_reviews(reviews_path)
    else:
        reviews = load_reviews(directory / EFFECTIVE_REVIEWS_NAME)
    tickets_path = directory / TICKETS_NAME
    if tickets_path.is_file():
        reviews = attach_ticket_authorizations(reviews, load_tickets(tickets_path))
    check_strategies = tuple(
        manifest.get("check_strategies", ("never", "fallback", "always"))
    )
    reopened = verify_state_file(state_path, config, reviews, check_strategies)

    signoff_checks = []
    signoffs_dir = directory / "signoffs"
    if signoffs_dir.is_dir():
        for signoff_path in sorted(signoffs_dir.glob("*.json")):
            if signoff_path.name == "INDEX.json":
                continue
            signoff = json.loads(signoff_path.read_text(encoding="utf-8"))
            stored = signoff.pop("signoff_sha256", None)
            computed = canonical_hash(signoff)
            signoff_checks.append(
                {
                    "file": signoff_path.name,
                    "ticket_id": signoff.get("ticket_id"),
                    "hash_ok": stored == computed,
                    "catalog_id_ok": signoff.get("catalog_id")
                    == manifest.get("catalog_id"),
                    "state_hash_ok": signoff.get("state_sha256")
                    == manifest.get("state_sha256"),
                    "manifest_hash_ok": signoff.get("manifest_canonical_sha256")
                    == manifest.get("manifest_canonical_sha256"),
                }
            )
    passed = (
        receipt_ok
        and state_hash_ok
        and state_alias_hash_ok
        and manifest_hash_ok
        and reopened["passed"]
        and all(
            item["hash_ok"]
            and item["catalog_id_ok"]
            and item["state_hash_ok"]
            and item["manifest_hash_ok"]
            for item in signoff_checks
        )
    )
    report = {
        "passed": passed,
        "checked_at": utc_now_iso(),
        "catalog_id": manifest.get("catalog_id"),
        "catalog_revision": manifest.get("catalog_revision"),
        "receipt_chain_ok": receipt_ok,
        "receipt_errors": receipt_errors,
        "receipt_count": len(receipts),
        "state_hash_ok": state_hash_ok,
        "state_alias_hash_ok": state_alias_hash_ok,
        "manifest_hash_ok": manifest_hash_ok,
        "signoff_checks": signoff_checks,
        "review_count": len(reviews),
        "matching": reopened,
    }
    if receipt_out is not None:
        atomic_write_bytes(receipt_out, canonical_json(report))
    return report


def supplement_catalog(
    catalog_dir: Union[str, pathlib.Path],
    supplement_reviews: Union[
        str, pathlib.Path, Sequence[ReviewRow], Sequence[Mapping[str, Any]]
    ],
    output: Union[str, pathlib.Path],
    supplement_tickets: Union[
        None, str, pathlib.Path, Sequence[SignedTicket], Sequence[Mapping[str, Any]]
    ] = None,
    source: Union[None, str, pathlib.Path, Drain] = None,
    config_path: Union[None, str, pathlib.Path] = None,
    readonly: bool = True,
    force: bool = False,
) -> CatalogBuildResult:
    catalog_path = pathlib.Path(catalog_dir)
    manifest = json.loads((catalog_path / MANIFEST_NAME).read_text(encoding="utf-8"))
    old_reviews = load_reviews(catalog_path / EFFECTIVE_REVIEWS_NAME)
    new_reviews = load_reviews(supplement_reviews)
    review_input = list(old_reviews) + list(new_reviews)

    old_tickets: List[SignedTicket] = []
    tickets_path = catalog_path / TICKETS_NAME
    if tickets_path.is_file():
        old_tickets = load_tickets(tickets_path)
    new_tickets = (
        load_tickets(supplement_tickets) if supplement_tickets is not None else []
    )
    merged_tickets = merge_ticket_sets(old_tickets, new_tickets)

    source_value: Union[str, pathlib.Path, Drain] = source
    if source_value is None:
        recorded_source = manifest.get("source", {}).get("source_path")
        if recorded_source and pathlib.Path(recorded_source).is_file():
            source_value = recorded_source
        else:
            source_value = catalog_path / manifest.get("state_file", STATE_NAME)
    config_value = config_path or (
        catalog_path / CONFIG_INI_NAME
        if (catalog_path / CONFIG_INI_NAME).is_file()
        else None
    )
    return build_readonly_catalog(
        source_value,
        output,
        reviews=review_input,
        tickets=merged_tickets,
        config_path=config_value,
        check_strategies=tuple(
            manifest.get("check_strategies", ("never", "fallback", "always"))
        ),
        strict_expected=bool(manifest.get("strict_expected", True)),
        compress_state=None,
        readonly=readonly,
        force=force,
        reuse_state_path=catalog_path / manifest.get("state_file", STATE_NAME),
        parent_receipts_path=catalog_path / LEDGER_NAME,
        catalog_revision=int(manifest.get("catalog_revision", 1)) + 1,
        parent_catalog_id=manifest.get("catalog_id"),
    )


def recover_catalog(
    catalog_dir: Union[str, pathlib.Path], clean_temp: bool = False
) -> Dict[str, Any]:
    directory = pathlib.Path(catalog_dir)
    receipt_ok, records, errors = verify_receipts(directory / LEDGER_NAME)
    temporary_files = [path for path in directory.rglob(".*.tmp") if path.is_file()]
    removed = []
    if clean_temp:
        for temporary in temporary_files:
            temporary.unlink()
            removed.append(str(temporary))
    last_event = records[-1].get("event") if records else None
    complete = receipt_ok and last_event in {
        "catalog_committed",
        "merge_report_written",
    }
    return {
        "catalog": str(directory),
        "recoverable": complete,
        "receipt_chain_ok": receipt_ok,
        "receipt_errors": errors,
        "last_event": last_event,
        "temporary_files": [str(path) for path in temporary_files],
        "removed_temporary_files": removed,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m drain3.readonly_catalog",
        description="Build, verify and supplement reopenable read-only Drain catalogs.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    build_parser = subparsers.add_parser(
        "build", help="Build a read-only Drain catalog"
    )
    build_parser.add_argument(
        "--source", required=True, help="Original Drain state file or state directory"
    )
    build_parser.add_argument(
        "--output", required=True, help="Output catalog directory"
    )
    build_parser.add_argument("--reviews", help="Review orders in JSON, JSONL or CSV")
    build_parser.add_argument(
        "--tickets", help="Signed ticket/allowlist file in JSON, JSONL or CSV"
    )
    build_parser.add_argument("--config", help="Drain3 INI configuration")
    build_parser.add_argument(
        "--check-strategy",
        action="append",
        choices=sorted(STRATEGY_ALIASES.values()),
        help="Strategy to verify; repeatable (default: all three)",
    )
    build_parser.add_argument(
        "--declared-only",
        action="store_true",
        help="Verify each row only with its declared strategy",
    )
    build_parser.add_argument(
        "--no-strict-expected",
        action="store_true",
        help="Accept any licensed cluster instead of requiring expected_cluster_id",
    )
    build_parser.add_argument(
        "--compress", action="store_true", help="Write base64-zlib JSONPickle state"
    )
    build_parser.add_argument(
        "--no-compress", action="store_true", help="Write plain JSONPickle state"
    )
    build_parser.add_argument(
        "--disable-cluster",
        action="append",
        type=int,
        default=[],
        help="Cluster ID to exclude as a stopped live cluster; repeatable",
    )
    build_parser.add_argument(
        "--no-tree-alignment",
        action="store_true",
        help="Disable deterministic tree route repair",
    )
    build_parser.add_argument(
        "--writable",
        action="store_true",
        help="Do not chmod output files and directories read-only",
    )
    build_parser.add_argument(
        "--force", action="store_true", help="Replace a non-empty output directory"
    )
    build_parser.add_argument(
        "--json", action="store_true", help="Print machine-readable result"
    )

    verify_parser = subparsers.add_parser("verify", help="Reopen and verify a catalog")
    verify_parser.add_argument("--catalog", required=True)
    verify_parser.add_argument("--reviews", help="Override effective review records")
    verify_parser.add_argument(
        "--receipt-out", help="Write verification receipt JSON to this path"
    )
    verify_parser.add_argument(
        "--json", action="store_true", help="Print machine-readable report"
    )

    supplement_parser = subparsers.add_parser(
        "supplement", help="Add a superseding review sheet as a new catalog revision"
    )
    supplement_parser.add_argument("--catalog", required=True)
    supplement_parser.add_argument("--reviews", required=True)
    supplement_parser.add_argument("--tickets")
    supplement_parser.add_argument("--source")
    supplement_parser.add_argument("--config")
    supplement_parser.add_argument("--output", required=True)
    supplement_parser.add_argument("--writable", action="store_true")
    supplement_parser.add_argument("--force", action="store_true")
    supplement_parser.add_argument("--json", action="store_true")

    recover_parser = subparsers.add_parser(
        "recover", help="Check receipt chain and incomplete temporary files"
    )
    recover_parser.add_argument("--catalog", required=True)
    recover_parser.add_argument("--clean-temp", action="store_true")
    recover_parser.add_argument("--json", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            check_strategies = (
                ()
                if args.declared_only
                else tuple(args.check_strategy or ("never", "fallback", "always"))
            )
            compress_state = None
            if args.compress and args.no_compress:
                raise ReadonlyCatalogError(
                    "--compress and --no-compress are mutually exclusive"
                )
            if args.compress:
                compress_state = True
            if args.no_compress:
                compress_state = False
            result = build_readonly_catalog(
                source=args.source,
                output=args.output,
                reviews=args.reviews,
                tickets=args.tickets,
                config_path=args.config,
                check_strategies=check_strategies,
                strict_expected=not args.no_strict_expected,
                compress_state=compress_state,
                disable_cluster_ids=args.disable_cluster,
                align_tree=not args.no_tree_alignment,
                readonly=not args.writable,
                force=args.force,
            )
            if args.json:
                print(
                    json.dumps(
                        result.to_dict(), ensure_ascii=False, indent=2, default=str
                    )
                )
            else:
                print(
                    f"catalog={result.catalog_id} ok={result.ok} output={result.output}"
                )
                if result.conflicts:
                    print(
                        f"conflicts={len(result.conflicts)} report={result.output / MERGE_REPORT_NAME}"
                    )
            return 0 if result.ok else 3
        if args.command == "verify":
            report = verify_catalog_directory(
                args.catalog, args.reviews, args.receipt_out
            )
            if args.json:
                print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
            else:
                print(
                    f"verified={report['passed']} catalog={report['catalog_id']} "
                    f"receipts={report['receipt_count']} rows={report['review_count']}"
                )
            return 0 if report["passed"] else 1
        if args.command == "supplement":
            result = supplement_catalog(
                args.catalog,
                args.reviews,
                args.output,
                supplement_tickets=args.tickets,
                source=args.source,
                config_path=args.config,
                readonly=not args.writable,
                force=args.force,
            )
            if args.json:
                print(
                    json.dumps(
                        result.to_dict(), ensure_ascii=False, indent=2, default=str
                    )
                )
            else:
                print(
                    f"catalog={result.catalog_id} ok={result.ok} output={result.output}"
                )
            return 0 if result.ok else 3
        if args.command == "recover":
            report = recover_catalog(args.catalog, args.clean_temp)
            if args.json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                print(
                    f"recoverable={report['recoverable']} last_event={report['last_event']} "
                    f"temp_files={len(report['temporary_files'])}"
                )
            return 0 if report["recoverable"] else 2
    except ReadonlyCatalogError as exc:
        parser.error(str(exc))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
