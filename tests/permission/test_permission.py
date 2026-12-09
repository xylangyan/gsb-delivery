# -*- coding: utf-8 -*-
from __future__ import unicode_literals

import pytest

from pypinyin import Style, pinyin
from pypinyin.permission import (
    PermissionVersion,
    ReadingPermission,
    permitted_lazy_pinyin,
    permitted_pinyin,
)
from pypinyin.permission.version import STYLE_TONE2


@pytest.fixture
def version():
    """题面中的三张行牌与两处词库许可。"""
    data = PermissionVersion(name='hang-cards')
    data = data.grant(
        '银行', {0: 'yín', 1: 'háng'},
        sources={1: '银行库'},
    )
    data = data.grant(
        '行走', {0: 'xíng', 1: 'zǒu'},
        sources={0: '行走库'},
    )
    # 只获准保留单字两项候选的行牌
    data = data.grant(
        '行', {0: ['háng', 'xíng']},
        sources={0: '单字候选库'},
    )
    return data


def test_two_output_styles_share_selection_and_source(version):
    tone = permitted_pinyin('银行', version, style=Style.TONE)
    tone2 = permitted_pinyin('银行', version, style=Style.TONE2)
    tone3 = permitted_pinyin('银行', version, style=Style.TONE3)
    assert tone == [['yín'], ['háng']]
    assert tone2 == [['yi2n'], ['ha2ng']]
    assert tone3 == [['yin2'], ['hang2']]
    assert version.source('银行', 1) == '银行库'
    assert version.source('行走', 0) == '行走库'


def test_same_character_keeps_scoped_readings(version):
    assert permitted_pinyin('银行', version) == [['yín'], ['háng']]
    assert permitted_pinyin('行走', version) == [['xíng'], ['zǒu']]
    # 许可只作用于自身词段，串在一起时各自取各自的读法
    assert permitted_lazy_pinyin(
        '银行行走', version, style=Style.TONE2
    ) == ['yi2n', 'ha2ng', 'xi2ng', 'zo3u']


def test_supplemental_sign_does_not_leak_to_other_card(version):
    # 另一项目给以姓氏命名的整词“任行”补签 háng
    updated = version.grant(
        '任行', {0: 'rén', 1: 'háng'},
        sources={1: '姓氏专用补签'},
    )
    assert permitted_pinyin('任行', updated, style=Style.TONE2) == \
        [['re2n'], ['ha2ng']]
    # 旧索引的错误不能重演：行走库那张牌仍是 xíng
    assert permitted_pinyin('行走', updated) == [['xíng'], ['zǒu']]
    assert updated.source('任行', 1) == '姓氏专用补签'
    assert updated.source('行走', 0) == '行走库'
    # 旧版本本身也没有被污染
    assert not version.contains('任行')


def test_single_character_card_keeps_two_candidates(version):
    assert version.get('行', 0) == ['háng', 'xíng']
    assert permitted_pinyin('行', version, heteronym=True) == \
        [['háng', 'xíng']]
    # 非多音字模式只取第一项候选
    assert permitted_pinyin('行', version) == [['háng']]
    permission = version.permission('行', 0)
    assert isinstance(permission, ReadingPermission)
    assert permission.is_single
    assert permission.reading == 'háng'
    assert permission.source == '单字候选库'


def test_phrase_permission_identity(version):
    permission = version.permission('银行', 1)
    assert permission.is_phrase
    assert permission.han == '行'
    assert permission.segment == '银行'
    assert permission.index == 1
    assert permission.reading == 'háng'


def test_phrase_permission_overrides_shorter_segment(version):
    # 单字许可给 háng，但更长的专用整词许可为准
    assert permitted_lazy_pinyin(
        '行走', version, style=Style.TONE
    ) == ['xíng', 'zǒu']
    assert permitted_pinyin('行走吧', version, style=Style.TONE2) == \
        [['xi2ng'], ['zo3u'], ['ba']]


def test_no_approval_falls_back_to_builtin(version):
    assert permitted_pinyin('你好', version) == pinyin('你好')
    assert permitted_lazy_pinyin('你好', version) == ['ni', 'hao']
    assert version.permission('你好', 0) is None


def test_missing_position_inside_permitted_phrase_falls_back(version):
    partial = version.grant('行路', {0: 'háng'})
    # 第 1 个字位没有许可，回退到内置单字库
    result = permitted_pinyin('行路', partial, style=Style.TONE2)
    assert result[0] == ['ha2ng']
    assert result[1] == ['lu4']


def test_non_han_characters_follow_errors_policy(version):
    assert permitted_pinyin('银行☆', version, errors='ignore') == \
        [['yín'], ['háng']]
    assert permitted_pinyin('银行☆', version) == \
        [['yín'], ['háng'], ['☆']]


def test_old_and_new_versions_answer_independently(version):
    updated = version.grant(
        '行走', {0: 'háng', 1: 'zǒu'},
        sources={0: '改签库'},
    )
    assert permitted_pinyin('行走', version) == [['xíng'], ['zǒu']]
    assert permitted_pinyin('行走', updated) == [['háng'], ['zǒu']]
    assert sorted(version.diff(updated)) == ['行走']


def test_reopen_volume_keeps_choices_and_sources(tmp_path, version):
    updated = version.grant(
        '任行', {0: 'rén', 1: 'háng'},
        sources={1: '姓氏专用补签'},
    )
    path = tmp_path / 'hang-volume.json'
    updated.save(str(path))

    reopened = PermissionVersion.open(str(path))
    assert sorted(updated.diff(reopened)) == []
    for style in (Style.TONE, Style.TONE2, Style.TONE3):
        assert permitted_pinyin('银行', reopened, style=style) == \
            permitted_pinyin('银行', updated, style=style)
        assert permitted_pinyin('任行', reopened, style=style) == \
            permitted_pinyin('任行', updated, style=style)
    assert reopened.source('银行', 1) == '银行库'
    assert reopened.source('任行', 1) == '姓氏专用补签'
    assert reopened.get('行', 0) == ['háng', 'xíng']


def test_tone2_style_input_is_normalized():
    data = PermissionVersion().grant(
        '银行', {0: 'yi2n', 1: 'ha2ng'},
        sources={1: '数字声调库'},
        style=STYLE_TONE2,
    )
    assert permitted_pinyin('银行', data) == [['yín'], ['háng']]
    assert data.source('银行', 1) == '数字声调库'


def test_revoke_restores_fallback(version):
    revoked = version.revoke('行走')
    assert not revoked.contains('行走')
    # 整词许可撤销后，仍在生效的单字“行”牌接管这个字位
    assert permitted_pinyin('行走', revoked) == [['háng'], ['zǒu']]
    assert sorted(version.diff(revoked)) == ['行走']
    # 其他词段的许可不受撤销影响
    assert revoked.contains('银行')

    # 单字许可也撤销后，才完全回退到内置词语库
    fully_revoked = revoked.revoke('行')
    assert permitted_pinyin('行走', fully_revoked) == \
        [['xíng'], ['zǒu']]
    assert not fully_revoked.contains('行')


def test_local_regrant_cost_is_independent_of_volume_size():
    small = PermissionVersion().grant(
        '行走', {0: 'xíng', 1: 'zǒu'}
    )
    big = small
    for index in range(400):
        big = big.grant(
            '标签%03d' % index,
            {0: 'biāo', 1: 'qiān', 2: 'líng', 3: 'líng', 4: 'líng'},
        )

    small_nodes = small.store.reachable_node_count(small.root)
    big_nodes = big.store.reachable_node_count(big.root)
    assert big_nodes > small_nodes + 400

    small_regrant = small.grant('行走', {0: 'háng', 1: 'zǒu'})
    big_regrant = big.grant('行走', {0: 'háng', 1: 'zǒu'})

    small_delta = small.store.reachable_node_count(
        small_regrant.root
    ) - small_nodes
    big_delta = big.store.reachable_node_count(
        big_regrant.root
    ) - big_nodes
    # 新增节点只取决于词段长度（根到词段的路径），与整卷规模无关
    assert small_delta == big_delta
    assert small_delta <= len('行走') + 1

    assert sorted(big.diff(big_regrant)) == ['行走']
    assert permitted_pinyin('行走', big, style=Style.TONE2) == \
        [['xi2ng'], ['zo3u']]
    assert permitted_pinyin('行走', big_regrant, style=Style.TONE2) == \
        [['ha2ng'], ['zo3u']]


def test_source_only_regrant_is_still_a_change(version):
    updated = version.grant(
        '行走', {0: 'xíng', 1: 'zǒu'},
        sources={0: '行走库补签'},
    )
    # 读音不变，但来处变更同样是一次改签
    assert sorted(version.diff(updated)) == ['行走']
    assert updated.source('行走', 0) == '行走库补签'
    assert permitted_pinyin('行走', updated) == [['xíng'], ['zǒu']]


def test_invalid_inputs_are_rejected():
    with pytest.raises(ValueError):
        PermissionVersion().grant('', {0: 'xíng'})
    with pytest.raises(ValueError):
        PermissionVersion().grant('行', {3: 'xíng'})
    with pytest.raises(ValueError):
        PermissionVersion().grant('行', {0: 'xíng'}, style='unknown')
    with pytest.raises(ValueError):
        PermissionVersion().grant('行', {0: []})
