"""馆藏旧 MARC 回读工具包。

模块划分：

* ``builder``  —— 手工拼装 MARC21 传输格式字节，保证 leader 第 9 位与
  字段原始字节完全可控；
* ``model``    —— 字段溯源引用、校勘组、回读结果与出库回执的数据结构；
* ``collation`` —— NFC/NFD 规范化与已签校勘组核对；
* ``reread``   —— 用真实 ``pymarc.MARCReader`` 按口径 strict/force_utf8 回读；
* ``planning`` —— 交接声明冲突判定、许可证分卷与方案比较；
* ``scenario`` —— 短卷甲/乙/丙的完整演示与中文回执。
"""

from legacy_reread.builder import (
    build_record,
    build_supply_volumes,
    EXPLICIT_CP1251_RECORD,
)
from legacy_reread.collation import CollationGroup, GroupMember
from legacy_reread.model import FieldRef, ReadResult, Receipt
from legacy_reread.planning import (
    SPLIT_PLANS,
    evaluate_handoff,
    evaluate_split_plan,
    compare_plans,
    build_receipts,
)
from legacy_reread.reread import APPROVED_POLICIES, Policy, reread, index_results

__all__ = [
    "build_record",
    "build_supply_volumes",
    "EXPLICIT_LATIN1_RECORD",
    "CollationGroup",
    "GroupMember",
    "FieldRef",
    "ReadResult",
    "Receipt",
    "SPLIT_PLANS",
    "evaluate_handoff",
    "evaluate_split_plan",
    "compare_plans",
    "build_receipts",
    "APPROVED_POLICIES",
    "Policy",
    "reread",
    "index_results",
]
