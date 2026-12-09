# -*- coding: utf-8 -*-
from __future__ import unicode_literals

from functools import partial

import jaconv

HIRAGANA = (
    'ぁあぃいぅうぇえぉおかがきぎくぐけげこごさざしじすずせぜそぞた',
    'だちぢっつづてでとどなにぬねのはばぱひびぴふぶぷへべぺほぼぽま',
    'みむめもゃやゅゆょよらりるれろわをんーゎゐゑゕゖゔゝゞ・「」。、',
)
FULL_KANA = (
    'ァアィイゥウェエォオカガキギクグケゲコゴサザシジスズセゼソゾタ',
    'ダチヂッツヅテデトドナニヌネノハバパヒビピフブプヘベペホボポマ',
    'ミムメモャヤュユョヨラリルレロワヲンーヮヰヱヵヶヴヽヾ・「」。、',
)
HALF_KANA = (
    'ｧｱｨｲｩｳｪｴｫｵｶｶﾞｷｷﾞｸｸﾞｹｹﾞｺｺﾞｻｻﾞｼｼﾞｽｽﾞｾｾﾞｿｿﾞﾀ',
    'ﾀﾞﾁﾁﾞｯﾂﾂﾞﾃﾃﾞﾄﾄﾞﾅﾆﾇﾈﾉﾊﾊﾞﾊﾟﾋﾋﾞﾋﾟﾌﾌﾞﾌﾟﾍﾍﾞﾍﾟﾎﾎﾞﾎﾟﾏ',
    'ﾐﾑﾒﾓｬﾔｭﾕｮﾖﾗﾘﾙﾚﾛﾜｦﾝｰヮヰヱヵヶｳﾞヽヾ･｢｣｡､',
)
HALF_ASCII = (
    '!"#$%&\'()*+,-./:;<=>?@[\\]^_`~',
    'ABCDEFGHIJKLMNOPQRSTUVWXYZ',
    'abcdefghijklmnopqrstuvwxyz{|} ',
)
HALF_DIGIT = '0123456789'
FULL_ASCII = (
    '！＂＃＄％＆＇（）＊＋，－．／：；＜＝＞？＠［＼］＾＿｀～',
    'ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ',
    'ａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ｛｜｝　',
)
FULL_DIGIT = '０１２３４５６７８９'


def _compare(mathod, lhs, rhs):
    for i in range(len(lhs)):
        assert mathod(lhs[i]) == rhs[i]


def _concat(*iterables):
    result = ''
    for iterable in iterables:
        result += ''.join(iterable)
    return result


def test_hira2kata():
    assert jaconv.hira2kata('ともえまみ') == 'トモエマミ'
    assert jaconv.hira2kata('まどまぎ', ignore='ど') == 'マどマギ'
    _compare(jaconv.hira2kata, HIRAGANA, FULL_KANA)


def test_hira2hkata():
    assert jaconv.hira2hkata('ともえまみ') == 'ﾄﾓｴﾏﾐ'
    assert jaconv.hira2hkata('ともえまみ', ignore='み') == 'ﾄﾓｴﾏみ'
    _compare(jaconv.hira2hkata, HIRAGANA, HALF_KANA)


def test_kata2hira():
    assert jaconv.kata2hira('巴マミ') == '巴まみ'
    assert jaconv.kata2hira('マミサン', ignore='ン') == 'まみさン'
    _compare(jaconv.kata2hira, FULL_KANA, HIRAGANA)


def test_h2z():
    assert jaconv.h2z('ﾃｨﾛﾌｨﾅｰﾚ') == 'ティロフィナーレ'
    assert jaconv.h2z('ﾃｨﾛﾌｨﾅｰﾚ', ignore='ｨ') == 'テｨロフｨナーレ'
    _compare(jaconv.h2z, HALF_KANA, FULL_KANA)
    _compare(partial(jaconv.h2z, ascii=True), HALF_ASCII, FULL_ASCII)
    _compare(partial(jaconv.h2z, digit=True), HALF_DIGIT, FULL_DIGIT)

    for ascii in (True, False):
        for digit in (True, False):
            for kana in (True, False):
                before = _concat(
                    FULL_KANA, HALF_KANA, FULL_ASCII, HALF_ASCII, FULL_DIGIT, HALF_DIGIT
                )
                after = _concat(
                    FULL_KANA,
                    FULL_KANA if kana else HALF_KANA,
                    FULL_ASCII,
                    FULL_ASCII if ascii else HALF_ASCII,
                    FULL_DIGIT,
                    FULL_DIGIT if digit else HALF_DIGIT,
                )
                converted = jaconv.h2z(before, ascii=ascii, digit=digit, kana=kana)
                assert converted == after


def test_z2h():
    assert jaconv.z2h('ティロフィナーレ') == 'ﾃｨﾛﾌｨﾅｰﾚ'
    assert jaconv.z2h('ティロフィナーレ', ignore='ィ') == 'ﾃィﾛﾌィﾅｰﾚ'
    _compare(partial(jaconv.z2h, kana=True), FULL_KANA, HALF_KANA)
    _compare(partial(jaconv.z2h, ascii=True), FULL_ASCII, HALF_ASCII)
    _compare(partial(jaconv.z2h, digit=True), FULL_DIGIT, HALF_DIGIT)

    for ascii in (True, False):
        for digit in (True, False):
            for kana in (True, False):
                before = _concat(
                    FULL_KANA, HALF_KANA, FULL_ASCII, HALF_ASCII, FULL_DIGIT, HALF_DIGIT
                )
                after = _concat(
                    HALF_KANA if kana else FULL_KANA,
                    HALF_KANA,
                    HALF_ASCII if ascii else FULL_ASCII,
                    HALF_ASCII,
                    HALF_DIGIT if digit else FULL_DIGIT,
                    HALF_DIGIT,
                )
                converted = jaconv.z2h(before, ascii=ascii, digit=digit, kana=kana)
                assert converted == after


def test_normalize():
    assert jaconv.normalize('ﾃｨﾛ･フィナ〜レ', 'NFKC') == 'ティロ・フィナーレ'
    assert jaconv.normalize(_concat(HALF_KANA, FULL_DIGIT), 'NFKC') == ''.join(
        FULL_KANA
    ) + ''.join(HALF_DIGIT)


def test_kana2alphabet():
    assert jaconv.kana2alphabet('まみさん') == 'mamisan'
    assert jaconv.kana2alphabet('はっとり') == 'hattori'
    assert jaconv.kana2alphabet('はっ') == 'haxtsu'
    assert jaconv.kana2alphabet('ぽっ') == 'poxtsu'
    assert jaconv.kana2alphabet('ふぁふぃふぇふぉ') == 'fafifefo'
    assert jaconv.kana2alphabet('っって') == 'xtsutte'
    assert jaconv.kana2alphabet('ゔぃーた') == 'vi-ta'

    # Single small kana
    assert jaconv.kana2alphabet('ゅ') == 'yu'
    assert jaconv.kana2alphabet('ゃ') == 'ya'
    assert jaconv.kana2alphabet('ょ') == 'yo'

    # Small kana at start
    assert jaconv.kana2alphabet('ゅい') == 'yui'

    # Small kana in middle (non-standard pattern)
    assert jaconv.kana2alphabet('さくらゅい') == 'sakurayui'

    # Valid 拗音 patterns should still work
    assert jaconv.kana2alphabet('きゅ') == 'kyu'
    assert jaconv.kana2alphabet('りゅう') == 'ryuu'


def text_kata2alphabet():
    assert jaconv.kata2alphabet('マミサン') == 'mamisan'
    assert jaconv.kata2alphabet('ドッグ ドグー') == 'doggu doguu'
    assert jaconv.kata2alphabet('ボッチ') == 'botchi'
    assert jaconv.kata2alphabet('ファイナルファンタジー') == 'fainarufantaji-'
    assert jaconv.kata2alphabet('アツイ') == 'atsui'
    assert jaconv.kata2alphabet('イトウ') == 'itoh'
    assert jaconv.kata2alphabet('オオタク') == 'ohtaku'
    assert jaconv.kata2alphabet('ナンバ') == 'namba'
    assert jaconv.kata2alphabet('シバ') == 'siba'
    assert jaconv.kata2alphabet('シバ') == 'shiba'
    assert jaconv.kata2alphabet('ハンエイ') == 'hannei'

    # Small kana at start
    assert jaconv.kana2alphabet('ュイ') == 'yui'

    # Small kana in middle (non-standard pattern)
    assert jaconv.kana2alphabet('サクラュイ') == 'sakurayui'

    # Valid 拗音 patterns should still work
    assert jaconv.kana2alphabet('キュ') == 'kyu'
    assert jaconv.kana2alphabet('リュウ') == 'ryuu'


def test_alphabet2kana():
    assert jaconv.alphabet2kana('mamisan') == 'まみさん'
    assert jaconv.alphabet2kana('doggu doguu') == 'どっぐ どぐう'
    assert jaconv.alphabet2kana('botchi') == 'ぼっち'
    assert jaconv.alphabet2kana('fainarufantaji-') == 'ふぁいなるふぁんたじー'
    assert jaconv.alphabet2kana('atsui') == 'あつい'
    assert jaconv.alphabet2kana('itoh') == 'いとう'
    assert jaconv.alphabet2kana('ohtaku') == 'おおたく'
    assert jaconv.alphabet2kana('namba') == 'なんば'
    assert jaconv.alphabet2kana('siba') == 'しば'
    assert jaconv.alphabet2kana('shiba') == 'しば'
    assert jaconv.alphabet2kana('hannei') == 'はんえい'


def test_alphabet2julius():
    assert jaconv.hiragana2julius('てんき') == 't e N k i'
    assert jaconv.hiragana2julius('やったー') == 'y a q t a:'
    assert jaconv.hiragana2julius('かわいいいいい') == 'k a w a i:'
    assert jaconv.hiragana2julius('やろうぜ') == 'y a r o: z e'
    assert (
        jaconv.hiragana2julius('てんきすごくいいいいいい') == 't e N k i s u g o k u i:'
    )


def test_enlarge_smallkana():
    assert jaconv.enlarge_smallkana('キュゥべえ') == 'キユウべえ'
    assert jaconv.enlarge_smallkana('しゃえい') == 'しやえい'
    assert jaconv.enlarge_smallkana('しゅみ') == 'しゆみ'
    assert jaconv.enlarge_smallkana('きょういっぱい') == 'きよういつぱい'
    assert jaconv.enlarge_smallkana('霞ヶ関') == '霞ケ関'
    assert jaconv.enlarge_smallkana('一ヵ月') == '一カ月'
    assert jaconv.enlarge_smallkana('シャトー') == 'シヤトー'
    assert jaconv.enlarge_smallkana('チューリップ') == 'チユーリツプ'
    assert jaconv.enlarge_smallkana('ショート') == 'シヨート'
    assert jaconv.enlarge_smallkana('きょういっぱい', 'っ') == 'きよういっぱい'
    assert jaconv.enlarge_smallkana('きょういっぱい', 'ょっ') == 'きょういっぱい'


def test_reconcile_example_candidates():
    import jaconv

    result = jaconv.reconcile(
        ['おうか', 'おおか'],
        boundaries=[2],
        alphabet=[{'start': 0, 'end': 2, 'value': 'ou'},
                  {'start': 2, 'end': 3, 'value': 'ka'}],
        julius=[{'start': 0, 'end': 2, 'value': 'o:'},
                {'start': 2, 'end': 3, 'value': 'k a'}],
    )
    assert result['status'] == 'confirmed'
    assert result['manuscript'] == 'おうか'
    words = result['solutions'][0]['words']
    assert [word['text'] for word in words] == ['おう', 'か']
    assert words[0]['alphabet'] == 'ou'
    assert words[0]['julius'] == 'o:'
    assert result['confirmed'][0]['boundary_after'] is True


def test_reconcile_ambiguous_without_alphabet():
    import jaconv

    result = jaconv.reconcile(
        ['おうか', 'おおか'],
        boundaries=[1, 2],
        julius=[{'value': 'o:'}, {'value': 'k a'}],
    )
    assert result['status'] == 'ambiguous'
    assert set(solution['manuscript'] for solution in result['solutions']) == {
        'おうか', 'おおか'}
    assert result['divergent_position'] == 1


def test_reconcile_rejects_alphabet_split_against_julius():
    import jaconv

    result = jaconv.reconcile(
        ['おうか', 'おおか'],
        boundaries=[1, 2],
        alphabet=[{'value': 'o'}, {'value': 'uka'}],
        julius=[{'start': 0, 'end': 2, 'value': 'o:'},
                {'start': 2, 'end': 3, 'value': 'k a'}],
    )
    assert result['status'] == 'incompatible'
    assert 'ou' in result['explanation']


def test_reconcile_whole_alphabet_keeps_boundaries():
    import jaconv

    result = jaconv.reconcile(
        ['おうか', 'おおか'],
        boundaries=[1, 2],
        alphabet='ouka',
        julius=[{'value': 'o:'}, {'value': 'k a'}],
    )
    assert result['status'] == 'ambiguous'
    assert [solution['boundaries'] for solution in result['solutions']] == [
        [2], [2]]
    assert result['solutions'][0]['words'][0]['text'] == 'おう'


def test_reconcile_token_positions():
    import jaconv

    result = jaconv.reconcile(
        'おうか',
        boundaries=[1, 2],
        alphabet='ouka',
        julius=[{'start': 0, 'end': 2, 'token_count': 1},
                {'start': 2, 'end': 3, 'token_count': 2}],
    )
    assert result['status'] == 'confirmed'
    assert [solution['boundaries'] for solution in result['solutions']] == [[2]]


def test_reconcile_shared_word_card_choices():
    import jaconv

    cards = [{
        'card': 'K1',
        'choices': ['おう', 'おお'],
        'occurrences': [
            {'ticket': 'alphabet', 'start': 0, 'end': 2, 'value': 'ou'},
            {'ticket': 'julius', 'start': 0, 'end': 2, 'value': 'o:'},
        ],
    }]
    result = jaconv.reconcile(
        'おう', boundaries=[], cards=cards, alphabet='ou', julius='o:')
    assert result['status'] == 'confirmed'
    assert result['solutions'][0]['cards'] == {'K1': 'おう'}


def test_reconcile_conflicting_cards_reported():
    import jaconv

    cards = [{
        'card': 'K1',
        'choices': ['おう', 'おお'],
        'occurrences': [
            {'ticket': 'alphabet', 'start': 0, 'end': 2, 'value': 'ou',
             'ticket_name': 'first'},
            {'ticket': 'alphabet', 'start': 0, 'end': 2, 'value': 'oo',
             'ticket_name': 'second'},
        ],
    }]
    result = jaconv.reconcile(
        'おお', boundaries=[], cards=cards, alphabet='oo', julius='o:')
    assert result['status'] == 'incompatible'
    conflict = result['card_conflicts'][0]
    assert conflict['reason'] == 'conflict'
    assert conflict['card'] == 'K1'
    names = set(ticket['ticket_name'] for ticket in conflict['tickets'])
    assert names == {'first', 'second'}


def test_reconcile_two_lookalike_cards_stay_independent():
    import jaconv

    cards = [
        {'card': 'A', 'choices': ['おう', 'おお'],
         'occurrences': [{'ticket': 'julius', 'value': 'o:'}]},
        {'card': 'B', 'choices': ['おう', 'おお'],
         'occurrences': [{'ticket': 'alphabet', 'value': 'oo'}]},
    ]
    result = jaconv.reconcile(
        'おお', boundaries=[], cards=cards, alphabet='oo', julius='o:')
    assert result['status'] == 'ambiguous'
    chosen = [solution['cards'] for solution in result['solutions']]
    assert {'K1': 'おう'} not in chosen
    assert all(entry['B'] == 'おお' for entry in chosen)


def test_reconcile_card_occupied_front_half():
    import jaconv

    cards = [{
        'card': 'K1',
        'choices': ['おう', 'おお'],
        'occurrences': [{'ticket': 'alphabet', 'start': 0, 'end': 2,
                         'value': 'ou'}],
    }]
    result = jaconv.reconcile(
        'おうか', boundaries=[], cards=cards, alphabet='ouka',
        julius='o: k a')
    assert result['status'] == 'confirmed'
    assert result['solutions'][0]['cards'] == {'K1': 'おう'}


def test_reconcile_incremental_patch_is_smaller():
    import jaconv

    words = ['とうきょう', 'おうか', 'おおか', 'しんぶん'] * 50
    manuscript = ''.join(words)
    starts = []
    ends = []
    position = 0
    for word in words:
        starts.append(position)
        position += len(word)
        ends.append(position)
    alphabet = [{'start': s, 'end': e, 'value': jaconv.kana2alphabet(w)}
                for s, e, w in zip(starts, ends, words)]
    julius = [{'start': s, 'end': e, 'value': jaconv.hiragana2julius(w)}
              for s, e, w in zip(starts, ends, words)]
    reconciler = jaconv.Reconciler(max_cache_bytes=64 * 1024 * 1024)
    first = reconciler.check(
        manuscript, boundaries=ends[:-1],
        tickets={'alphabet': alphabet, 'julius': julius})
    assert first['status'] == 'confirmed'
    index = 40
    patched = (manuscript[:starts[index]] + 'か'
               + manuscript[starts[index] + 1:])
    replacement = patched[starts[index]:ends[index]]
    alphabet[index] = {
        'start': starts[index], 'end': ends[index],
        'value': jaconv.kana2alphabet(replacement)}
    julius[index] = {
        'start': starts[index], 'end': ends[index],
        'value': jaconv.hiragana2julius(replacement)}
    second = reconciler.check(
        patched, boundaries=ends[:-1],
        tickets={'alphabet': alphabet, 'julius': julius})
    assert second['status'] == 'confirmed'
    assert second['solutions'][0]['words'][index]['text'] == replacement
    assert reconciler.stats['incremental_hits'] == 1


def test_reconcile_token_position_mismatch_explained():
    import jaconv

    result = jaconv.reconcile(
        'おうか', boundaries=[2],
        alphabet='ouka',
        julius=[{'start': 0, 'end': 2, 'token_count': 1,
                 'token_start': 6}, {'start': 2, 'end': 3, 'token_count': 2}],
    )
    assert result['status'] == 'incompatible'
    assert 'token range' in result['explanation']


def test_reconcile_accepts_gap_notes_and_boundary_dicts():
    import jaconv

    for boundaries in ('gap:2', 'gap:1+', {'2': True, '1': False}, 2):
        result = jaconv.reconcile(
            ['おうか', 'おおか'], boundaries=boundaries,
            alphabet=['ou', 'ka'], julius=['o:', 'k a'])
        assert result['status'] == 'confirmed'
        assert result['solutions'][0]['boundaries'] == [2]


def test_reconcile_whole_token_count_constraint():
    import jaconv

    result = jaconv.reconcile(
        'おうか', boundaries=[1, 2], alphabet='ouka', julius='o:  k a')
    assert result['status'] == 'confirmed'
    wrong = jaconv.reconcile(
        'おうか', boundaries=[1, 2], alphabet='ouka',
        julius={'whole': 'o:  k a', 'token_count': 1})
    assert wrong['status'] == 'incompatible'


def test_reconcile_incremental_does_not_force_ambiguity():
    import jaconv

    reconciler = jaconv.Reconciler()
    first = reconciler.check(
        ['おうか', 'おおか'], boundaries=[1, 2],
        alphabet='ouka', julius=[{'value': 'o:'}, {'value': 'k a'}])
    assert first['status'] == 'ambiguous'
    second = reconciler.check(
        ['おうか', 'おおか'], boundaries=[1, 2],
        alphabet=[{'value': 'ou'}, {'value': 'ka'}],
        julius=[{'value': 'o:'}, {'value': 'k a'}])
    assert second['status'] == 'confirmed'


def test_reconcile_word_count_mismatch_is_reported():
    import jaconv

    result = jaconv.reconcile(
        'おうか', boundaries=[1, 2], alphabet=['ouka'],
        julius=[{'value': 'o:'}, {'value': 'k a'}])
    assert result['status'] == 'incompatible'
    assert 'different word counts' in result['explanation']
