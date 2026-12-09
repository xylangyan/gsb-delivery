"""结算服务的 Ion 编解码与保真工具。

统一处理 Ion 文本 / 二进制两种真实表示，保证：

* Decimal 精度（指数）与负零符号在文本、二进制、日志、快照、回包间逐次保留；
* 注解（``voucher`` / ``signed`` / ``line`` 等）参与等值判断与指纹；
* 结构化的规范指纹可用于去重与幂等判定。
"""

from __future__ import annotations

import hashlib
from decimal import Decimal
from io import BytesIO
from typing import Any, Iterable, Iterator

from amazon.ion.core import IonType, Timestamp
from amazon.ion.simple_types import IonPyDict, IonPyList, IonPyNull, IonPySymbol
from amazon.ion.simpleion import dump, load, loads
from amazon.ion.symbols import SymbolToken

_IVM = b"\xe0\x01\x00\xea"


def is_binary(data: bytes | str) -> bool:
    """通过 Ion 版本魔数判断是否为二进制 Ion。"""
    return isinstance(data, (bytes, bytearray)) and bytes(data[:4]) == _IVM


def load_one(data: bytes | str) -> Any:
    """解析单个 Ion 值，文本与二进制自动识别。"""
    return loads(data, single_value=True)


def load_stream(data: bytes | str) -> list[Any]:
    """解析多值 Ion 流。"""
    return list(loads(data, single_value=False))


def iter_stream(fp) -> Iterator[Any]:
    """惰性迭代 Ion 流，避免大批原票一次性驻留内存。"""
    for value in load(fp, single_value=False, parse_eagerly=False):
        yield value


def dump_one(value: Any, binary: bool) -> bytes:
    """序列化单个 Ion 值；``binary=True`` 输出二进制 Ion，否则输出文本。"""
    buffer = BytesIO()
    dump(value, buffer, binary=binary)
    return buffer.getvalue()


def dump_stream(values: Iterable[Any], binary: bool) -> bytes:
    """把可迭代对象作为多值 Ion 流序列化。"""
    buffer = BytesIO()
    dump(list(values), buffer, binary=binary, sequence_as_stream=True)
    return buffer.getvalue()


def ion_struct(annotations: Iterable[str] = (), pairs: Iterable[tuple[str, Any]] = ()) -> IonPyDict:
    """构造带注解的 Ion struct。"""
    struct = IonPyDict()
    struct.ion_annotations = tuple(_token(name) for name in annotations)
    for key, value in pairs:
        struct[key] = value
    return struct


def ion_list(annotations: Iterable[str] = (), values: Iterable[Any] = ()) -> IonPyList:
    """构造带注解的 Ion list。"""
    lst = IonPyList(list(values))
    lst.ion_annotations = tuple(_token(name) for name in annotations)
    return lst


def _token(text: str) -> SymbolToken:
    return SymbolToken(text, None, None)


def annotations_of(value: Any) -> tuple[str, ...]:
    raw = getattr(value, "ion_annotations", ())
    return tuple(a.text if isinstance(a, SymbolToken) else str(a) for a in raw)


def is_ion_null(value: Any) -> bool:
    return isinstance(value, IonPyNull)


def is_struct(value: Any) -> bool:
    """Ion struct 在 ion-python 里可能是 IonPyDict（非 dict 子类）或普通 dict。"""
    return isinstance(value, (IonPyDict, dict)) or hasattr(value, "items")


def is_list(value: Any) -> bool:
    return isinstance(value, (IonPyList, list, tuple))


def null_type_name(value: Any) -> str:
    ion_type = getattr(value, "ion_type", IonType.NULL)
    return ion_type.name


def is_negative_zero(value: Decimal) -> bool:
    """区分 ``-0.00`` 与 ``0.00``（Decimal 数值相等但符号不同）。"""
    return value == 0 and value.is_signed()


def decimal_exponent(value: Decimal) -> int:
    return value.as_tuple().exponent


def canonical_form(value: Any) -> Any:
    """生成与表示无关的规范结构。

    规则：struct 键排序；Decimal 取 ``str()``（保留指数与负零）；
    注解与 null 的 Ion 类型一并入模。该结构同时服务于深等值与指纹。
    """
    if isinstance(value, Decimal):
        return ("dec", str(value))
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int):
        return ("int", value)
    if isinstance(value, str):
        return ("str", value)
    if isinstance(value, (bytes, bytearray)):
        return ("blob", bytes(value))
    if isinstance(value, Timestamp):
        return ("ts", str(value))
    if isinstance(value, IonPySymbol):
        return ("sym", value.text)
    if value is None or is_ion_null(value):
        return ("null", null_type_name(value))
    anns = annotations_of(value)
    if isinstance(value, IonPyDict) or isinstance(value, dict):
        items = sorted((str(k), canonical_form(v)) for k, v in value.items())
        body = ("struct", tuple(items))
    elif isinstance(value, (IonPyList, list, tuple)):
        body = ("list", tuple(canonical_form(v) for v in value))
    else:
        raise TypeError(f"不支持的 Ion 值类型: {type(value)!r}")
    if anns:
        return ("ann", anns, body)
    return body


def deep_equal(left: Any, right: Any) -> bool:
    """注解、Decimal 指数、负零、null 类型敏感的深等值。"""
    return canonical_form(left) == canonical_form(right)


def canonical_fingerprint(value: Any) -> str:
    """对规范结构做确定性文本渲染后取 SHA-256，返回十六进制摘要。

    不启动 Ion writer：大批明细逐笔取指纹时，纯 Python 渲染比二进制序列化
    快一个数量级，且与表示无关、跨进程稳定。
    """
    payload = _render(canonical_form(value)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _render(node: Any) -> str:
    if isinstance(node, tuple):
        return "(" + ",".join(_render(item) for item in node) + ")"
    if isinstance(node, list):
        return "[" + ",".join(_render(item) for item in node) + "]"
    if isinstance(node, bytes):
        return "b" + repr(node)
    if isinstance(node, str):
        return repr(node)
    if isinstance(node, bool):
        return "true" if node else "false"
    if node is None:
        return "null"
    return str(node)


def require_decimal(value: Any, field: str) -> Decimal:
    if not isinstance(value, Decimal):
        raise TypeError(f"字段 {field} 必须是 Ion decimal，实际为 {type(value).__name__}")
    return value
