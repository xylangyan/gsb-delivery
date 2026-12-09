# -*- coding: utf-8 -*-
"""读取许可版本的拼音转换器。

转换规则：

* 命中整词许可时，词段内每个字位采用许可读音；
* 命中单字许可时，启用多音字模式（``heteronym=True``）会返回该字位
  获准保留的全部候选，否则只取第一个候选；
* 没有任何许可命中的字位（无批准读法）回退到内置的
  词语/单字拼音库，行为与 :func:`pypinyin.pinyin` 一致；
* 较短词段与更长的专用整词许可在文本中重叠时，
  分词阶段按最长匹配优先选取整词，整词许可为准。
"""
from __future__ import unicode_literals

from pypinyin.constants import RE_HANS, Style
from pypinyin.converter import UltimateConverter
from pypinyin.core import Pinyin
from pypinyin.seg import mmseg
from pypinyin.seg.simpleseg import simple_seg


class PermissionConverter(UltimateConverter):
    """优先使用许可版本读音的转换器。"""

    def __init__(self, version, v_to_u=False, neutral_tone_with_five=False,
                 tone_sandhi=False, **kwargs):
        super(PermissionConverter, self).__init__(
            v_to_u=v_to_u,
            neutral_tone_with_five=neutral_tone_with_five,
            tone_sandhi=tone_sandhi,
            **kwargs
        )
        self._version = version

    def _phrase_pinyin(self, phrase, style, heteronym, errors, strict):
        if not self._version.contains(phrase):
            return super(PermissionConverter, self)._phrase_pinyin(
                phrase, style, heteronym, errors, strict
            )

        pinyin_list = []
        for index, han in enumerate(phrase):
            readings = self._version.get(phrase, index)
            if readings is None:
                # 词段已许可但个别字位没有签读音，回退到内置单字库
                pinyin_list.extend(
                    self._single_pinyin(
                        han, style, heteronym, errors, strict
                    )
                )
            else:
                pinyin_list.append(readings)
        return pinyin_list


class PermissionPinyin(Pinyin):
    """基于 :class:`PermissionVersion` 做分词与读音选择的入口。"""

    def __init__(self, version, converter=None, **kwargs):
        self._version = version
        super(PermissionPinyin, self).__init__(
            converter or PermissionConverter(version), **kwargs
        )

    def get_seg(self, **kwargs):
        version = self._version

        def permission_seg(hans):
            result = []
            for part in simple_seg(hans):
                if not RE_HANS.match(part):
                    result.append(part)
                    continue
                result.extend(_cut_permitted(version, part))
            return result

        return permission_seg


def _cut_permitted(version, text):
    """在汉字串上优先切出许可词段，其余部分交给内置分词。"""
    result = []
    index = 0
    total = len(text)
    while index < total:
        matched = version.store.longest_prefix(version.root, text, index)
        if matched is None:
            next_index = index + 1
            while next_index < total and \
                    version.store.longest_prefix(
                        version.root, text, next_index
                    ) is None:
                next_index += 1
            result.extend(list(mmseg.seg.cut(text[index:next_index])))
            index = next_index
        else:
            result.append(matched)
            index += len(matched)
    return result


def permitted_pinyin(hans, version, style=Style.TONE, heteronym=False,
                     errors='default', strict=True,
                     v_to_u=False, neutral_tone_with_five=False):
    """按许可版本把汉字转换为拼音列表。

    参数含义与 :func:`pypinyin.pinyin` 相同，额外的 ``version``
    指定生效的读音许可版本。
    """
    converter = PermissionConverter(
        version,
        v_to_u=v_to_u,
        neutral_tone_with_five=neutral_tone_with_five,
    )
    return PermissionPinyin(version, converter).pinyin(
        hans, style=style, heteronym=heteronym,
        errors=errors, strict=strict
    )


def permitted_lazy_pinyin(hans, version, style=Style.NORMAL,
                          errors='default', strict=True,
                          v_to_u=False, neutral_tone_with_five=False,
                          tone_sandhi=False):
    """按许可版本把汉字转换为每字一个读音的拼音列表。

    参数含义与 :func:`pypinyin.lazy_pinyin` 相同，额外的 ``version``
    指定生效的读音许可版本。
    """
    converter = PermissionConverter(
        version,
        v_to_u=v_to_u,
        neutral_tone_with_five=neutral_tone_with_five,
        tone_sandhi=tone_sandhi,
    )
    return PermissionPinyin(version, converter).lazy_pinyin(
        hans, style=style, errors=errors, strict=strict
    )
