# -*- coding: utf-8 -*-
"""读音许可卷的版本管理与持久化。

一个 :class:`PermissionVersion` 指向许可存储中的某一个根节点。
改签会返回一个新版本，旧版本仍然可用，可以分别重新打开查询；
版本可以保存到磁盘（分卷），重新打开后选择与来处保持不变，
无论查询时使用声调字母还是声调数字风格。
"""
from __future__ import unicode_literals

import io
import json

from pypinyin.compat import text_type
from pypinyin.contrib.tone_convert import tone2_to_tone
from pypinyin.permission.store import PermissionStore, ReadingPermission

#: 带声调字母的许可输入风格
STYLE_TONE = 'tone'
#: 带声调数字（如 ``hang2``）的许可输入风格
STYLE_TONE2 = 'tone2'

_VERSION = 1


class PermissionVersion(object):
    """某个许可卷在某一时刻的只读版本。"""

    def __init__(self, store=None, root=None, name=None):
        self.store = store or PermissionStore()
        self.root = root if root is not None else self.store.empty_root
        self.name = name

    # -- 查询 ---------------------------------------------------------------

    def get(self, segment, index):
        """取词段某字位获准的读音列表，未命中返回 ``None``。"""
        return self.store.get(self.root, segment, index)

    def source(self, segment, index):
        """取词段某字位许可的来处，未命中返回 ``None``。"""
        return self.store.source(self.root, segment, index)

    def permission(self, segment, index):
        """取一条完整的 :class:`ReadingPermission`，未命中返回 ``None``。"""
        readings = self.get(segment, index)
        if readings is None:
            return None
        return ReadingPermission(
            han=segment[index],
            segment=segment,
            index=index,
            reading=readings[0],
            source=self.source(segment, index),
        )

    def contains(self, segment):
        """词段是否存在有效许可。"""
        return self.store.contains(self.root, segment)

    def segments(self):
        """版本中全部已许可的词段。"""
        return self.store.segments(self.root)

    def is_phrase_permission(self, segment):
        """词段是否持有整词许可。"""
        return self.contains(segment) and len(segment) > 1

    # -- 改签 ---------------------------------------------------------------

    def grant(self, segment, readings, sources=None, style=STYLE_TONE):
        """补签一个词段的许可，返回新版本。

        :param segment: 确切词段
        :param readings: ``{字位位置: 读音}``；单字许可的字位可以给
                         候选读音列表，整词许可每个字位给一个读音
        :param sources: 可选的 ``{字位位置: 来处}``
        :param style: ``'tone'``（带声调字母）或 ``'tone2'``（声调数字）
        """
        normalized = dict(
            (index, self._normalize_reading(value, style))
            for index, value in readings.items()
        )
        for index in normalized:
            self._check_index(segment, index)
        new_root = self.store.put(
            self.root, segment, normalized, sources=sources
        )
        return PermissionVersion(self.store, new_root, self.name)

    def revoke(self, segment):
        """撤销一个词段的全部许可，返回新版本。"""
        new_root = self.store.remove(self.root, segment)
        return PermissionVersion(self.store, new_root, self.name)

    def diff(self, other):
        """与另一个版本比较，返回真正改签过的词段集合。"""
        return self.store.changed_segments(self.root, other.root)

    # -- 持久化 -------------------------------------------------------------

    def save(self, path):
        """把当前版本保存为一个分卷文件。"""
        payload = {
            'version': _VERSION,
            'name': self.name,
            'permissions': self._serialize(),
        }
        with io.open(path, 'w', encoding='utf-8') as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2,
                      sort_keys=True)

    @classmethod
    def open(cls, path):
        """重新打开一个分卷文件，许可内容与来处原样恢复。"""
        with io.open(path, 'r', encoding='utf-8') as fp:
            payload = json.load(fp)
        version = cls(name=payload.get('name'))
        for item in payload.get('permissions', []):
            version = version.grant(
                item['segment'],
                dict(
                    (entry['index'], entry['readings'])
                    for entry in item['entries']
                ),
                sources=dict(
                    (entry['index'], entry['source'])
                    for entry in item['entries']
                    if entry.get('source') is not None
                ),
            )
        return version

    # -- 内部辅助 ------------------------------------------------------------

    def _serialize(self):
        permissions = []
        for segment in self.segments():
            node_permissions = []
            terminal = self.store._walk(self.root, segment)
            for index in sorted(terminal.readings):
                node_permissions.append({
                    'index': index,
                    'readings': terminal.readings[index],
                    'source': terminal.sources.get(index)
                    if terminal.sources else None,
                })
            permissions.append({
                'segment': segment,
                'entries': node_permissions,
            })
        return permissions

    @staticmethod
    def _check_index(segment, index):
        if not isinstance(index, int) or index < 0 or index >= len(segment):
            raise ValueError(
                '字位位置 %s 超出词段 %r 的范围' % (index, segment)
            )

    @staticmethod
    def _normalize_reading(value, style):
        if isinstance(value, (list, tuple)):
            values = list(value)
        else:
            values = [value]
        if style == STYLE_TONE2:
            values = [tone2_to_tone(item) for item in values]
        elif style != STYLE_TONE:
            raise ValueError(
                "不支持的许可风格 %r，可选 'tone' 或 'tone2'" % style
            )
        for value in values:
            if not isinstance(value, text_type) or not value:
                raise ValueError('许可读音必须是非空字符串')
        return values
