"""Usage 说明书换版对账引擎。

只调用 docopt 的解析接口（docopt / ParsedOptions / DocoptExit），
default_help=False、options_first 由各解析方案显式给定，
不手写任何缩写或参数准入规则，也不启动说明书里描述的任何程序。

收件键由"读取清单"逐位置取值拼成元组。每个位置三种状态严格分开：
  ACCEPTED   -- 该位置接受读取且拿到非 None 值（保留原类型，含 bool/list）
  NONE_VALUE -- 该位置接受读取但值就是 None
  MISSING    -- 原样字典键不在 ParsedOptions 里（仅 dict 读取可能出现）
属性读取永远不会是 MISSING：属性不存在时 ParsedOptions.__getattr__ 返回 None。
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from enum import Enum
from typing import Any

from docopt import DocoptExit
from docopt import ParsedOptions
from docopt import docopt


class ReadKind(Enum):
    ATTR = "attr"
    DICT = "dict"


class PositionState(Enum):
    ACCEPTED = "accepted"
    NONE_VALUE = "none"
    MISSING = "missing"


@dataclass(frozen=True)
class ReadPosition:
    """收件键上的一个读取位置。"""

    key: str
    kind: ReadKind

    @classmethod
    def attr(cls, key: str) -> "ReadPosition":
        return cls(key=key, kind=ReadKind.ATTR)

    @classmethod
    def dict(cls, key: str) -> "ReadPosition":
        return cls(key=key, kind=ReadKind.DICT)

    @property
    def label(self) -> str:
        if self.kind is ReadKind.ATTR:
            return f".{self.key}"
        return f"[{self.key!r}]"


@dataclass(frozen=True)
class PositionRead:
    position: ReadPosition
    state: PositionState
    value: Any = None


@dataclass(frozen=True)
class ParseScheme:
    """一次实际牵涉的解析方案：Usage 分支 + Options 选项表 + options_first。"""

    usage: str
    options_table: str
    options_first: bool

    @property
    def docstring(self) -> str:
        return f"{self.usage.rstrip()}\n\n{self.options_table.rstrip()}\n"


@dataclass(frozen=True)
class ReadManifest:
    """某个采集代码版本的固定取值清单（版本化，可撤回）。"""

    manifest_id: str
    code_version: str
    positions: tuple[ReadPosition, ...]


@dataclass
class TemplateReceipt:
    """一份 argv 模板在某个解析方案 + 读取清单下的核对回条。"""

    scheme: ParseScheme
    manifest_id: str
    argv: tuple[str, ...]
    accepted: bool
    reads: list[PositionRead] = field(default_factory=list)
    raw: ParsedOptions | None = None
    error: str | None = None

    @property
    def intake_key(self) -> tuple[Any, ...] | None:
        if not self.accepted:
            return None
        return tuple(r.value for r in self.reads)

    @property
    def state_vector(self) -> tuple[PositionState, ...] | None:
        if not self.accepted:
            return None
        return tuple(r.state for r in self.reads)


@dataclass(frozen=True)
class Batch:
    """一张历史批单：批单号、来源、时段、复用的 argv 模板。"""

    batch_no: str
    source: str
    period: str
    template_id: str
    argv: tuple[str, ...]


def parse_once(
    scheme: ParseScheme, argv: tuple[str, ...]
) -> tuple[bool, ParsedOptions | None, str | None]:
    """用真实 docopt 解析一次；返回 (是否接受, ParsedOptions, 拒绝原因)。"""
    try:
        parsed = docopt(
            scheme.docstring,
            argv=list(argv),
            default_help=False,
            options_first=scheme.options_first,
        )
    except DocoptExit as exc:
        return False, None, str(exc).splitlines()[0]
    return True, parsed, None


def read_position(parsed: ParsedOptions, position: ReadPosition) -> PositionRead:
    if position.kind is ReadKind.DICT:
        if position.key not in parsed:
            return PositionRead(position, PositionState.MISSING, None)
        value = parsed[position.key]
    else:
        value = getattr(parsed, position.key)
    if value is None:
        return PositionRead(position, PositionState.NONE_VALUE, None)
    return PositionRead(position, PositionState.ACCEPTED, value)


def build_receipt(
    scheme: ParseScheme,
    manifest: ReadManifest,
    argv: tuple[str, ...],
) -> TemplateReceipt:
    accepted, parsed, error = parse_once(scheme, argv)
    receipt = TemplateReceipt(
        scheme=scheme,
        manifest_id=manifest.manifest_id,
        argv=argv,
        accepted=accepted,
        error=error,
    )
    if accepted and parsed is not None:
        receipt.raw = parsed
        receipt.reads = [read_position(parsed, pos) for pos in manifest.positions]
    return receipt


@dataclass
class CodeVersion:
    """采集代码的一个版本：固定解析方案 + 固定读取清单。"""

    code_version: str
    scheme: ParseScheme
    manifest: ReadManifest
    withdrawn: bool = False


class ReconciliationLedger:
    """档案组对账台：登记版本、模板、批单，缓存有限模板的核对回条。"""

    def __init__(self) -> None:
        self.versions: dict[str, CodeVersion] = {}
        self._receipt_cache: dict[
            tuple[Any, str, tuple[str, ...]], TemplateReceipt
        ] = {}
        self.templates: dict[str, tuple[str, ...]] = {}
        self.batches: list[Batch] = []
        self.parse_calls = 0

    def register_version(self, version: CodeVersion) -> None:
        self.versions[version.code_version] = version

    def withdraw_manifest(self, code_version: str) -> None:
        """撤回某一版本的读取清单；已签发的回条仍可查，但不再用于新核对。"""
        self.versions[code_version].withdrawn = True

    def register_template(
        self, template_id: str, argv: list[str] | tuple[str, ...]
    ) -> None:
        self.templates[template_id] = tuple(argv)

    def admit_batch(
        self, batch_no: str, source: str, period: str, template_id: str
    ) -> Batch:
        """按交接次序分配批单号；同一段号码可重用一份精确 argv 模板。"""
        if template_id not in self.templates:
            raise KeyError(f"未知模板 {template_id!r}")
        batch = Batch(
            batch_no, source, period, template_id, self.templates[template_id]
        )
        self.batches.append(batch)
        return batch

    @staticmethod
    def _cache_key(
        scheme: ParseScheme, manifest_id: str, argv: tuple[str, ...]
    ) -> tuple[Any, str, tuple[str, ...]]:
        return (scheme, manifest_id, argv)

    def receipt_for(self, code_version: str, template_id: str) -> TemplateReceipt:
        version = self.versions[code_version]
        argv = self.templates[template_id]
        key = self._cache_key(version.scheme, version.manifest.manifest_id, argv)
        if key not in self._receipt_cache:
            self.parse_calls += 1
            self._receipt_cache[key] = build_receipt(
                version.scheme, version.manifest, argv
            )
        return self._receipt_cache[key]

    def batch_receipt(self, batch_no: str, code_version: str) -> TemplateReceipt:
        batch = self._require_batch(batch_no)
        return self.receipt_for(code_version, batch.template_id)

    def _require_batch(self, batch_no: str) -> Batch:
        for batch in self.batches:
            if batch.batch_no == batch_no:
                return batch
        raise KeyError(f"未知批单号 {batch_no!r}")

    def explain_batch(self, batch_no: str) -> dict[str, dict[str, Any]]:
        """按批单号查两版实际结果及每个取值的出处。"""
        batch = self._require_batch(batch_no)
        report: dict[str, dict[str, Any]] = {
            "batch_no": batch.batch_no,
            "source": batch.source,
            "period": batch.period,
            "template_id": batch.template_id,
            "argv": list(batch.argv),
            "versions": {},
        }
        for code_version, version in self.versions.items():
            receipt = self.receipt_for(code_version, batch.template_id)
            report["versions"][code_version] = self._explain_receipt(version, receipt)
        return report

    @staticmethod
    def _explain_receipt(
        version: CodeVersion, receipt: TemplateReceipt
    ) -> dict[str, Any]:
        info: dict[str, Any] = {
            "manifest_id": version.manifest.manifest_id,
            "manifest_withdrawn": version.withdrawn,
            "accepted": receipt.accepted,
            "error": receipt.error,
        }
        if not receipt.accepted:
            info["intake_key"] = None
            info["reads"] = []
            return info
        info["raw_dict"] = dict(receipt.raw) if receipt.raw is not None else {}
        info["reads"] = [
            {
                "position": read.position.label,
                "kind": read.position.kind.value,
                "key": read.position.key,
                "state": read.state.value,
                "value": read.value,
                "value_type": type(read.value).__name__
                if read.state is PositionState.ACCEPTED
                else None,
            }
            for read in receipt.reads
        ]
        info["intake_key"] = list(receipt.intake_key or ())
        return info

    def directed_transitions(
        self, old_version: str, new_version: str
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """汇总 (旧状态 -> 新状态) 的有向变化件数与首个对应原批单号。

        状态标签：accepted(键) 用 key=<元组> 表示；待处理统一为 pending。
        只统计状态实际发生变化的批单；键相同（含同为待处理）不计入。
        """
        summary: dict[tuple[str, str], dict[str, Any]] = {}
        for batch in self.batches:
            old_receipt = self.receipt_for(old_version, batch.template_id)
            new_receipt = self.receipt_for(new_version, batch.template_id)
            old_state = _state_label(old_receipt)
            new_state = _state_label(new_receipt)
            if old_state == new_state:
                continue
            entry = summary.setdefault(
                (old_state, new_state),
                {"count": 0, "first_batch_no": batch.batch_no, "batch_nos": []},
            )
            entry["count"] += 1
            entry["batch_nos"].append(batch.batch_no)
        return summary

    def migrations_by_period_and_source(
        self,
        old_version: str,
        new_version: str,
        period: str | None = None,
        source: str | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """按时段和原来源分别查迁入（in）/迁出（out）。

        out: 旧版在某收件键、新版不在该键；in: 新版在某收件键、旧版不在。
        待处理批单列在 pending 桶。
        """
        inbound: list[dict[str, Any]] = []
        outbound: list[dict[str, Any]] = []
        for batch in self.batches:
            if period is not None and batch.period != period:
                continue
            if source is not None and batch.source != source:
                continue
            old_receipt = self.receipt_for(old_version, batch.template_id)
            new_receipt = self.receipt_for(new_version, batch.template_id)
            old_key = old_receipt.intake_key
            new_key = new_receipt.intake_key
            if old_receipt.accepted and old_key != new_key:
                outbound.append(
                    {
                        "batch_no": batch.batch_no,
                        "source": batch.source,
                        "period": batch.period,
                        "from_key": old_key,
                        "to_key": new_key,
                    }
                )
            if new_receipt.accepted and old_key != new_key:
                inbound.append(
                    {
                        "batch_no": batch.batch_no,
                        "source": batch.source,
                        "period": batch.period,
                        "from_key": old_key,
                        "to_key": new_key,
                    }
                )
        return {"in": inbound, "out": outbound}

    def affected_templates(
        self,
        old_version: str,
        new_version: str,
        explicitly_replaced: set[str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """按一次变更实际牵涉的解析方案，重新核对有限模板（不逐批单调用原库）。

        方案（usage/options_table/options_first）相同、读取清单实际口径
        （positions 顺序与键）相同、模板 argv 相同、且未被此次替换明确点名
        的模板，直接沿用原核对回条；其余有限模板才重新核对。
        """
        explicitly_replaced = explicitly_replaced or set()
        old = self.versions[old_version]
        new = self.versions[new_version]
        same_scheme = old.scheme == new.scheme
        same_positions = old.manifest.positions == new.manifest.positions
        report: dict[str, dict[str, Any]] = {
            "scheme_changed": not same_scheme,
            "positions_changed": not same_positions,
            "reused_receipts": [],
            "rechecked_templates": [],
        }
        for template_id, argv in self.templates.items():
            old_receipt = self.receipt_for(old_version, template_id)
            can_reuse = (
                same_scheme
                and same_positions
                and template_id not in explicitly_replaced
            )
            if can_reuse:
                report["reused_receipts"].append(template_id)
                continue
            new_receipt = self.receipt_for(new_version, template_id)
            report["rechecked_templates"].append(
                {
                    "template_id": template_id,
                    "argv": list(argv),
                    "old_accepted": old_receipt.accepted,
                    "new_accepted": new_receipt.accepted,
                    "old_key": old_receipt.intake_key,
                    "new_key": new_receipt.intake_key,
                    "changed": _state_label(old_receipt) != _state_label(new_receipt),
                }
            )
        return report


def _state_label(receipt: TemplateReceipt) -> str:
    if not receipt.accepted:
        return "pending"
    return f"key={receipt.intake_key!r}"
