"""手工拼装 MARC21 传输格式字节。

不经过 :class:`pymarc.Record` 的写回路径，直接按 MARC21 结构拼字节，
这样 leader 第 9 位（编码标志）与每个数据字段的原始字节完全由调用方
决定，回读时拿到的就是供应批的原始字节来源。
"""

from pymarc.constants import (
    DIRECTORY_ENTRY_LEN,
    END_OF_FIELD,
    END_OF_RECORD,
    LEADER_LEN,
    SUBFIELD_INDICATOR,
)


def _control_field_bytes(tag, data):
    """控制字段：数据 + 字段结束符。"""
    return data + END_OF_FIELD.encode("ascii")


def _data_field_bytes(indicators, subfields):
    """数据字段：两位指示符 + 若干 ``\\x1f`` 子字段 + 字段结束符。

    ``subfields`` 为 ``[(code, bytes), ...]``，值保持原始字节不做解码。
    """
    body = indicators.encode("ascii")
    for code, value in subfields:
        body += SUBFIELD_INDICATOR.encode("ascii") + code.encode("ascii") + value
    return body + END_OF_FIELD.encode("ascii")


def build_record(fields, coding_flag=" "):
    """按给定字段清单拼出一条完整 MARC21 记录字节。

    :param fields: 每项为 ``(tag, raw_bytes)``，``raw_bytes`` 已包含
        字段结束符 ``\\x1e``。
    :param coding_flag: leader 第 9 位，``" "`` 表示 MARC-8，``"a"`` 表示
        UTF-8。Record 构造时会把 10/11 位固定成 ``22``、末尾固定 ``4500``，
        这里同样照做，使拼出的 leader 与 pymarc 写回风格一致。
    :return: 完整记录 ``bytes``。
    """
    directory = b""
    data = b""
    offset = 0
    for tag, field_bytes in fields:
        directory += ("%03s" % tag).encode("ascii")
        directory += ("%04d%05d" % (len(field_bytes), offset)).encode("ascii")
        data += field_bytes
        offset += len(field_bytes)
    directory += END_OF_FIELD.encode("ascii")
    data += END_OF_RECORD.encode("ascii")

    base_address = LEADER_LEN + len(directory)
    record_length = base_address + len(data)
    # 标准 24 字节 leader：0-4 记录长 / 5-8 记录标头 / 9 编码标志 /
    # 10-11 "22" / 12-16 基地址 / 17 空格 / 18 编目形式 "a" / 19 空格 /
    # 20-23 "4500"。
    leader = (
        ("%05d" % record_length)
        + "nam "
        + coding_flag
        + "22"
        + ("%05d" % base_address)
        + " a 4500"
    )
    return leader.encode("ascii") + directory + data


def directory_index(raw_record):
    """从原始记录字节解析字段目录，返回 ``{tag: (length, offset)}``。

    目录长度由 leader 12-16 位的基地址推导，不靠解码后的字段反推。
    """
    base_address = int(raw_record[12:17])
    directory = raw_record[LEADER_LEN : base_address - 1].decode("ascii")
    entries = {}
    for start in range(0, len(directory), DIRECTORY_ENTRY_LEN):
        entry = directory[start : start + DIRECTORY_ENTRY_LEN]
        entries[entry[0:3]] = (int(entry[3:7]), int(entry[7:12]))
    return entries


# ---- 短卷甲：MARC-8 录的 E2(0xE2 组合重音) + e，leader 不标 a --------------

# MARC-8 ANSEL G1 中 0xE2 = U+0301 COMBINING ACUTE ACCENT（cflag=1）。
# 它是前缀组合符：E2 后接基础字母 e(0x65) 时，marc8_to_unicode 先收
# e 再挂 U+0301，末尾 NFC 合成 é(U+00E9)。
MARC8_E_ACUTE_TITLE = b"R\xe2esum\xe2e"          # -> "Résumé"
MARC8_E_ACUTE_AUTHOR = b"Dupont\xe2e, Jean."     # -> "Duponté, Jean."


def _volume_jia():
    fields = [
        ("001", _control_field_bytes("001", b"JIA-0001")),
        (
            "100",
            _data_field_bytes("1 ", [("a", MARC8_E_ACUTE_AUTHOR)]),
        ),
        (
            "245",
            _data_field_bytes(
                "10",
                [("a", MARC8_E_ACUTE_TITLE + b" /"), ("c", b"Jean Dupont.")],
            ),
        ),
    ]
    return {
        "volume_id": "JIA",
        "title": "短卷甲（MARC-8：E2 组合重音 + e）",
        "raw": build_record(fields, coding_flag=" "),
        "approved_policy": "marc8_leader",
        "coding_flag": " ",
    }


# ---- 短卷乙：真 UTF-8 的 C3 A9，leader 未标 a -------------------------------

UTF8_E_ACUTE_TITLE = b"R\xc3\xa9sum\xc3\xa9"
UTF8_E_ACUTE_AUTHOR = b"Dupont\xc3\xa9"
# 246 用 NFD 形态（e + 组合重音 U+0301 = 65 CC 81），实证 force_utf8
# 直读不做 NFC，馆方再做 NFC 才与预组构的 245 同形。
UTF8_NFD_TITLE = b"Re\xcc\x81sume\xcc\x81"


def _volume_yi():
    fields = [
        ("001", _control_field_bytes("001", b"YI-0002")),
        (
            "100",
            _data_field_bytes(
                "1 ",
                [("a", UTF8_E_ACUTE_AUTHOR + b", Jean.")],
            ),
        ),
        (
            "245",
            _data_field_bytes(
                "10",
                [("a", UTF8_E_ACUTE_TITLE + b" /"), ("c", b"Jean Dupont.")],
            ),
        ),
        ("246", _data_field_bytes("1 ", [("a", UTF8_NFD_TITLE)])),
    ]
    return {
        "volume_id": "YI",
        "title": "短卷乙（真 UTF-8：C3 A9，leader 未标 a）",
        "raw": build_record(fields, coding_flag=" "),
        "approved_policy": "utf8_forced",
        "coding_flag": " ",
    }


# ---- 短卷丙：另一校勘组的 ASCII 题名，含同名字段重复 -------------------------

ASCII_TITLE = b"Plain Catalog"
ASCII_AUTHOR = b"Smith, John."


def _volume_bing():
    fields = [
        ("001", _control_field_bytes("001", b"BING-0003")),
        ("100", _data_field_bytes("1 ", [("a", ASCII_AUTHOR)])),
        ("245", _data_field_bytes("10", [("a", ASCII_TITLE + b" /"), ("c", b"John Smith.")])),
        # 同一显示值的重复 245：只是又抄了一遍，不是同一次编目
        ("245", _data_field_bytes("10", [("a", ASCII_TITLE + b" /"), ("c", b"John Smith.")])),
    ]
    return {
        "volume_id": "BING",
        "title": "短卷丙（纯 ASCII 题名 + 同名重复 245）",
        "raw": build_record(fields, coding_flag=" "),
        "approved_policy": "marc8_leader",
        "coding_flag": " ",
    }


def build_supply_volumes():
    """构造甲、乙、丙三个供应卷的原始字节与获准口径说明。"""
    return {vol["volume_id"]: vol for vol in (_volume_jia(), _volume_yi(), _volume_bing())}

# ---- 普通显式已知编码（cp1251）记录，读法照旧 ------------------------------

_CP1251_TITLE = "Основы гидравлического расчета инженерных сетей"


def _explicit_cp1251_record():
    fields = [
        ("001", _control_field_bytes("001", b"CP1251-0004")),
        (
            "245",
            _data_field_bytes("10", [("a", _CP1251_TITLE.encode("cp1251") + b" /")]),
        ),
    ]
    return {
        "volume_id": "CP1251",
        "title": "显式 cp1251 编码卷（普通已知编码读法，不走 MARC-8/UTF-8 分支）",
        "raw": build_record(fields, coding_flag=" "),
        "approved_policy": "explicit_cp1251",
        "coding_flag": " ",
        "file_encoding": "cp1251",
        "expected_title": _CP1251_TITLE,
    }


EXPLICIT_CP1251_RECORD = _explicit_cp1251_record()
