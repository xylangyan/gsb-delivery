"""回读与回执的数据结构。

核心约束：只凭显示值相同不能把不同原字段说成同一次编目。因此每个
:class:`FieldRef` 都带稳定的原字段身份（卷 + 字段号 + 出现序号 + 子字段），
显示值再像也不会合并身份。
"""

from dataclasses import dataclass, field
from unicodedata import normalize


def nfc(value):
    """NFC 规范化；非字符串返回原值。"""
    if isinstance(value, str):
        return normalize("NFC", value)
    return value


def nfd(value):
    """NFD 规范化；非字符串返回原值。"""
    if isinstance(value, str):
        return normalize("NFD", value)
    return value

@dataclass(frozen=True)
class FieldRef:
    """指向某一卷里某条具体原数据字段的溯源引用。

    ``occurrence`` 是该 tag 在记录中的出现序号（0 起），因此同卷内重复
    出现的同名字段（例如丙卷两条 245）各自有独立身份，不会因显示值相同
    而被当成同一次编目。
    """

    volume_id: str
    tag: str
    occurrence: int
    subfield: str
    raw_bytes: bytes
    display: str
    cataloging_event: str
    source_policy: str

    @property
    def identity(self):
        """原字段稳定身份：卷 + tag + 出现序号 + 子字段。"""
        return (self.volume_id, self.tag, self.occurrence, self.subfield)

    @property
    def byte_hex(self):
        """该子字段原始字节的十六进制表示。"""
        return self.raw_bytes.hex(" ")

    @property
    def nfc_key(self):
        """馆里允许做的 NFC 规范化键。"""
        return nfc(self.display)

    @property
    def nfd_key(self):
        """NFD 规范化键，用于展示分解形态。"""
        return nfd(self.display)

    @property
    def nfc_changed(self):
        """NFC 是否真的改变了字形序列（区分组合/预组构来源）。"""
        return nfc(self.display) != self.display


@dataclass
class ReadResult:
    """一次真实 MARCReader 回读的完整结果。

    字节来源、字段目录长度、空结果与错误结果分别记录，互不混淆。
    """

    volume_id: str
    policy: str
    force_utf8: bool
    utf8_handling: str
    file_encoding: str
    source_bytes: bytes
    status: str  # "ok" | "empty" | "error"
    leader: str = ""
    coding_flag: str = ""
    directory_entry_count: int = 0
    directory_byte_len: int = 0
    field_refs: dict = field(default_factory=dict)
    exception_type: str = ""
    exception_message: str = ""
    error_chunk_hex: str = ""

    @property
    def source_hex(self):
        """整条记录原始字节的十六进制表示。"""
        return self.source_bytes.hex(" ")

    @property
    def source_byte_len(self):
        """整条记录原始字节长度。"""
        return len(self.source_bytes)


@dataclass
class Receipt:
    """一张出库回执：卷分配 + 可追溯原字段 + 退证说明。"""

    receipt_id: str
    plan_id: str
    volumes: list
    entries: list = field(default_factory=list)
    rejected_evidence: list = field(default_factory=list)
    ascii_verifiable: list = field(default_factory=list)
    notes: list = field(default_factory=list)

    def traceable_identities(self):
        """本回执上可追的原字段身份集合。"""
        return {ref.identity for ref in self.entries}