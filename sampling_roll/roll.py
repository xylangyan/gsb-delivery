"""采样卷出卷前的旧读口复核。

卷内每条已登记条目都是 3 字节定宽：结束位、原编号、示数编码字节。

- 结束位是编号最低位，按条目实际编号重算，工作人员录入的临时结束位不参与写带；
- 示数编码 = 录入值向下取整到十的倍数再除十，旧读口读回时乘十；
- 旧读口用 Struct + RepeatUntil 实读，停点只看实际读回的当前结束位，以及
  从本卷第一条到当前条的读回示数累计值（结束位为 1 或累计达到 40 即停）。

普通构建与读取仍走 :func:`build_roll` / :func:`read_roll`；:func:`release_roll`
在它们之上加一道闸门：先用原 Construct 声明把整卷写出来，再用旧读口实际重开，
只有首个停点恰好是清单最后一条时，才交出完整产物和真正的封缄位置。
"""

import io
from collections import namedtuple

from construct import (
    Byte,
    CheckError,
    Const,
    ConstError,
    Container,
    ExprAdapter,
    RepeatError,
    RepeatUntil,
    StreamError,
    Struct,
    ValidationError,
)

ENTRY_SIZE = 3
SEAL_BYTE = 0xFF
READBACK_SCALE = 10
READING_LIMIT = 40

# 示数字段：旧字段只能存“十”的倍数。录入值向下取整到十再除十写入，读回乘十。
reading_code = ExprAdapter(
    Byte,
    decoder=lambda obj, ctx: obj * READBACK_SCALE,
    encoder=lambda obj, ctx: obj // READBACK_SCALE,
)

# 条目在旧读口上的原始 Struct 声明。
entry_struct = Struct(
    "end_flag" / Byte,
    "number" / Byte,
    "reading" / reading_code,
)


def _stop_reason(entry, cumulative_reading):
    """旧读口封批条件：当前结束位为 1，或读回示数累计达到上限。"""
    if entry.end_flag:
        return "end_flag"
    if cumulative_reading >= READING_LIMIT:
        return "reading_limit"
    return None


def _seal_predicate(entry, parsed_entries, ctx):
    cumulative = sum(item.reading for item in parsed_entries)
    return _stop_reason(entry, cumulative) is not None


# 旧读口：RepeatUntil 读到封批，紧跟一个封缄字节。
roll_reader = Struct(
    "entries" / RepeatUntil(_seal_predicate, entry_struct),
    "seal" / Const(SEAL_BYTE, Byte),
)

# 不带封缄的旧读口：直接暴露 RepeatUntil 实际读到的条目和停点，供人工核对。
entries_reader = RepeatUntil(_seal_predicate, entry_struct)


class ReleaseError(CheckError):
    """旧读口复核未通过，拒绝出卷。诊断信息挂在 ``diagnostic`` 上。"""

    def __init__(self, message, diagnostic):
        super().__init__(message)
        self.diagnostic = diagnostic


class ApprovalError(CheckError):
    """没有任何批准候选能让旧读口在卷尾唯一停点停下。"""

    def __init__(self, message, cheapest=None):
        super().__init__(message)
        self.cheapest = cheapest


StopDiagnostic = namedtuple(
    "StopDiagnostic",
    ["line_number", "byte_offset", "end_flag", "reading", "cumulative_reading", "reason"],
)

EntryDiagnostic = namedtuple(
    "EntryDiagnostic",
    ["line_number", "byte_offset", "number", "end_flag", "reading", "cumulative_reading"],
)

RollDiagnostic = namedtuple(
    "RollDiagnostic",
    ["entries", "stop", "trailing", "readback_numbers", "expected_seal_offset", "seal_byte"],
)

ReleaseResult = namedtuple(
    "ReleaseResult",
    ["data", "seal_offset", "stop", "readback_numbers", "diagnostic"],
)


def _normalize_entry(entry, line_number):
    if not isinstance(entry, (dict, Container)):
        raise ValidationError(f"第 {line_number} 行不是已登记的条目映射: {entry!r}")
    if "number" not in entry or "reading" not in entry:
        raise ValidationError(f"第 {line_number} 行缺少 number/reading 字段: {entry!r}")
    number = entry["number"]
    reading = entry["reading"]
    if isinstance(number, bool) or not isinstance(number, int) or not 0 <= number <= 0xFF:
        raise ValidationError(f"第 {line_number} 行编号超出定宽字段范围: {number!r}")
    if isinstance(reading, bool) or not isinstance(reading, int) or reading < 0:
        raise ValidationError(f"第 {line_number} 行示数不是非负整数: {reading!r}")
    if reading // READBACK_SCALE > 0xFF:
        raise ValidationError(f"第 {line_number} 行示数编码超出单字节范围: {reading!r}")
    # 结束位按实际编号最低位重算，录入的临时结束位被故意忽略。
    return Container(end_flag=number & 1, number=number, reading=reading)


def normalize_entries(entries):
    if not isinstance(entries, (list, tuple)):
        raise ValidationError("交卷清单必须是条目列表")
    if not entries:
        raise ValidationError("交卷清单不能为空卷")
    return [_normalize_entry(entry, idx + 1) for idx, entry in enumerate(entries)]


def build_roll(entries):
    """普通构建入口：按原 Struct 字段声明写全部条目，末尾加封缄字节。"""
    normalized = normalize_entries(entries)
    body = b"".join(entry_struct.build(entry) for entry in normalized)
    return body + bytes([SEAL_BYTE])


def read_roll(data):
    """普通读取入口：旧读口 Struct + RepeatUntil 实际重开。"""
    return roll_reader.parse(data)


def scan_roll(data):
    """按定宽布局逐条解码并复算旧读口停点，只用于出卷诊断。

    停点规则与 :data:`roll_reader` 的 RepeatUntil 谓词同出一源；这里额外保留
    停点之后的条目和无停点情形，方便给出拒出原因而不是静默省掉。
    """
    stream = io.BytesIO(data)
    diagnostics = []
    readback_numbers = []
    cumulative = 0
    stop = None
    index = 0
    while True:
        offset = stream.tell()
        chunk = stream.read(ENTRY_SIZE)
        if len(chunk) < ENTRY_SIZE:
            stream.seek(offset)
            break
        entry = entry_struct.parse(chunk)
        cumulative += entry.reading
        readback_numbers.append(entry.number)
        diagnostic = EntryDiagnostic(
            line_number=index + 1,
            byte_offset=offset,
            number=entry.number,
            end_flag=bool(entry.end_flag),
            reading=entry.reading,
            cumulative_reading=cumulative,
        )
        diagnostics.append(diagnostic)
        if stop is None:
            reason = _stop_reason(entry, cumulative)
            if reason is not None:
                stop = StopDiagnostic(
                    line_number=index + 1,
                    byte_offset=offset,
                    end_flag=bool(entry.end_flag),
                    reading=entry.reading,
                    cumulative_reading=cumulative,
                    reason=reason,
                )
        index += 1
    trailing = diagnostics[stop.line_number :] if stop is not None else []
    expected_seal_offset = len(diagnostics) * ENTRY_SIZE
    seal_byte = stream.read(1)
    return RollDiagnostic(
        entries=diagnostics,
        stop=stop,
        trailing=trailing,
        readback_numbers=readback_numbers,
        expected_seal_offset=expected_seal_offset,
        seal_byte=seal_byte[0] if seal_byte else None,
    )


def _release_failure_message(diagnostic):
    if diagnostic.stop is None:
        last = diagnostic.entries[-1]
        return (
            "拒出：旧读口从头到尾没有停点。"
            f"最后一条（原行号 {last.line_number}，字节偏移 {last.byte_offset}）"
            f"读回累计示数 {last.cumulative_reading}，预期封缄偏移 "
            f"{diagnostic.expected_seal_offset}，不交部分短卷。"
        )
    stop = diagnostic.stop
    message = (
        "拒出：旧读口首个停点不是清单最后一条。"
        f"真正触发封批的是原行号 {stop.line_number}（字节偏移 {stop.byte_offset}），"
        f"触发条件 {stop.reason}，截至该项读回累计示数 {stop.cumulative_reading}。"
    )
    if diagnostic.trailing:
        behind = ", ".join(
            f"原行号 {item.line_number}（偏移 {item.byte_offset}，编号 {item.number}）"
            for item in diagnostic.trailing
        )
        message += f" 停点之后仍有获批条目，不得静默省掉：{behind}。"
    return message


def release_roll(entries):
    """出卷闸门：旧读口复核通过才给完整产物和真正封缄位置。

    工作人员交每卷的全部批准条目；临时结束位和显示单位都不能决定卷尾。
    复核以 :data:`roll_reader`（原 Struct + RepeatUntil）的实际重开为准，
    诊断由 :func:`scan_roll` 补全停点之后的条目信息。
    """
    normalized = normalize_entries(entries)
    data = build_roll(normalized)
    diagnostic = scan_roll(data)

    reader_entries = None
    reader_error = None
    try:
        parsed = roll_reader.parse(data)
        reader_entries = list(parsed.entries)
    except (ConstError, RepeatError, StreamError) as error:
        reader_error = error

    sealed = (
        reader_error is None
        and reader_entries is not None
        and len(reader_entries) == len(normalized)
        and diagnostic.stop is not None
        and diagnostic.stop.line_number == len(normalized)
        and not diagnostic.trailing
        and diagnostic.seal_byte == SEAL_BYTE
    )
    if not sealed:
        raise ReleaseError(_release_failure_message(diagnostic), diagnostic)

    return ReleaseResult(
        data=data,
        seal_offset=diagnostic.expected_seal_offset,
        stop=diagnostic.stop,
        readback_numbers=list(diagnostic.readback_numbers),
        diagnostic=diagnostic,
    )
