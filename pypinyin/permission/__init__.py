# -*- coding: utf-8 -*-
"""语境化的汉字读音许可。

一条读音许可描述三件事：

* **原始字位**：哪个汉字、它在词段中的哪个位置；
* **确切词段**：许可生效的词语范围；
* **采用的读音**：该字位获准使用的带声调拼音（及来处）。

许可的身份有三种：

* 单字许可（词段长度为 1）：一个字位上可以保留多个候选读音；
* 整词许可（词段长度大于 1）：词段中的每个字位只有一个有效读音；
* 无批准读法：没有任何许可命中的字位，查询结果为 ``None``，
  转换时回退到内置的单字/词语拼音库。

许可只作用于自身范围：较短词段与更长的专用整词许可重叠时，
以有效整词许可为准。不同词段的改签互不影响，
对一个词段的更正不会被旧索引错误地应用到另一个词段上。
"""
from pypinyin.permission.converter import (
    PermissionConverter,
    PermissionPinyin,
    permitted_lazy_pinyin,
    permitted_pinyin,
)
from pypinyin.permission.store import PermissionStore, ReadingPermission
from pypinyin.permission.version import PermissionVersion

__all__ = [
    'PermissionStore',
    'PermissionVersion',
    'ReadingPermission',
    'PermissionConverter',
    'PermissionPinyin',
    'permitted_pinyin',
    'permitted_lazy_pinyin',
]
