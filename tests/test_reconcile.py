"""
    test_reconcile
    ~~~~~~~~~~~~~~

    Tests for the two-station ULID printing reconciliation engine in
    :mod:`ulid.reconcile`.

    The numeric oracles are the ones fixed by the GSB1109-PERSONAL-62511 brief:
    the short scroll yields two shared real numbers and six original-print
    pairs; the alternate B sheet with right boundary ``M`` yields one real and
    four pairs; the long scroll yields ``2**24`` shared reals and ``2**72``
    pairs while a specified tail lookup returns each side's byte-first print.
"""
import json
import random
import subprocess
import sys
import tracemalloc

import pytest

import ulid
from ulid import reconcile as rc
from ulid.reconcile import (
    Reconciliation,
    build_report,
    count_original_pairs,
    count_shared_real_numbers,
    earliest_printing,
    long_excluded_evidence,
    long_excluded_sheet,
    long_jia_sheet,
    long_scroll,
    long_yi_sheet,
    make_sheet,
    reconcile,
    report_to_json,
    short_alt_scroll,
    short_yi_m_sheet,
    short_yi_sheet,
    short_jia_sheet,
    short_scroll,
)

ALL_ZERO = '0' * 26
Z25 = '0' * 25
LONG_SHARED_COUNT = 2 ** 24
LONG_PAIR_COUNT = 2 ** 72
LONG_PAIR_DECIMAL = '4722366482869645213696'
LONG_SHARED_DECIMAL = '16777216'


def test_package_exposes_reconcile_submodule():
    assert ulid.reconcile is rc
    assert hasattr(ulid, 'from_str')
    assert hasattr(ulid, 'parse')


# ---------------------------------------------------------------------------
# Short scroll: 甲 [0,P) x 乙 [1,p)
# ---------------------------------------------------------------------------

def test_short_scroll_spec_matches_brief_tables_and_bounds():
    jia = short_jia_sheet()
    yi = short_yi_sheet()
    assert jia.table[25] == '01IO'
    assert yi.table[25] == '01Lo'
    assert jia.region == (25, 26)
    assert yi.region == (25, 26)
    assert jia.lower == b'0' and jia.upper == b'P'
    assert yi.lower == b'1' and yi.upper == b'p'
    assert [slot for slot in jia.table[:25]] == ['0'] * 25
    assert [slot for slot in yi.table[:25]] == ['0'] * 25


def test_short_scroll_counts_two_reals_and_six_pairs():
    batch = short_scroll()
    assert batch.strategy == 'enumeration'
    assert batch.shared_real_count == 2
    assert batch.original_pair_count == 6
    assert batch.left_printing_count == 4
    assert batch.right_printing_count == 3
    assert batch.shared_reals() == [0, 1]


def test_short_scroll_earliest_printings_by_raw_byte_order():
    batch = short_scroll()
    first_zero_left, first_zero_right = batch.earliest_pair(0)
    first_one_left, first_one_right = batch.earliest_pair(1)

    assert first_zero_left == ALL_ZERO
    assert first_zero_right == Z25 + 'o'
    assert first_one_left == Z25 + '1'
    assert first_one_right == Z25 + '1'

    rows = batch.detail_for_reals([0, 1])
    by_real = {row['real']: row for row in rows}
    assert by_real[0]['left_printing_count'] == 2
    assert by_real[0]['right_printing_count'] == 1
    assert by_real[0]['pair_count'] == 2
    assert by_real[1]['left_printing_count'] == 2
    assert by_real[1]['right_printing_count'] == 2
    assert by_real[1]['pair_count'] == 4


@pytest.mark.parametrize('tail,expected_real,left_first,right_first,left_adm,right_adm', [
    ('0', 0, ALL_ZERO, Z25 + 'o', True, False),
    ('O', 0, ALL_ZERO, Z25 + 'o', True, False),
    ('1', 1, Z25 + '1', Z25 + '1', True, True),
    ('I', 1, Z25 + '1', Z25 + '1', True, False),
    ('o', 0, ALL_ZERO, Z25 + 'o', False, True),
])
def test_short_tail_lookup_returns_each_side_first_print(
        tail, expected_real, left_first, right_first, left_adm, right_adm):
    batch = short_scroll()
    result = batch.lookup(tail)
    assert result.query_kind == 'tail'
    assert result.real == expected_real
    assert result.left_first == left_first
    assert result.right_first == right_first
    assert result.left_first_region == left_first[25:]
    assert result.right_first_region == right_first[25:]
    assert result.left_query_admissible is left_adm
    assert result.right_query_admissible is right_adm
    assert result.left_query_admissible == rc.is_admissible_label(batch.left, result.query)
    assert result.right_query_admissible == rc.is_admissible_label(batch.right, result.query)


def test_short_full_label_lookup_accepts_original_printing():
    query = Z25 + 'L'
    batch = short_scroll()
    result = batch.lookup(query)
    assert result.query_kind == 'label'
    assert result.real == 1
    assert result.right_query_admissible is True
    assert result.left_query_admissible is False
    assert result.right_first == Z25 + '1'
    assert result.left_first == Z25 + '1'
    assert rc.is_admissible_label(batch.right, query)
    assert not rc.is_admissible_label(batch.left, query)


# ---------------------------------------------------------------------------
# Short alternate B sheet with right boundary M
# ---------------------------------------------------------------------------

def test_short_alt_m_bound_leaves_only_tail_real_one_and_four_pairs():
    alt = short_alt_scroll()
    yi_m = short_yi_m_sheet()
    assert yi_m.upper == b'M'
    assert alt.shared_real_count == 1
    assert alt.original_pair_count == 4
    assert alt.right_printing_count == 2
    assert alt.shared_reals() == [1]
    row = alt.detail_for_reals([1])[0]
    assert row['right_first'] == Z25 + '1'
    assert row['right_first'][25] == '1'
    assert row['pair_count'] == 4


def test_m_bound_excludes_lowercase_o_but_keeps_l():
    sheet = short_yi_m_sheet()
    assert rc.is_admissible_label(sheet, Z25 + '1')
    assert rc.is_admissible_label(sheet, Z25 + 'L')
    assert not rc.is_admissible_label(sheet, Z25 + 'o')
    assert not rc.is_admissible_label(sheet, Z25 + '0')


# ---------------------------------------------------------------------------
# Long scroll
# ---------------------------------------------------------------------------

def test_long_scroll_spec_covers_every_legal_prefix_string():
    jia = long_jia_sheet()
    yi = long_yi_sheet()
    assert list(jia.declared[:2]) == ['0', '1']
    assert list(jia.declared[2:]) == ['0O1I'] * 24
    assert list(yi.declared[2:]) == ['0O1I'] * 24
    assert jia.region == (2, 26)
    assert jia.lower == b'0' * 24
    assert jia.upper == b'P' * 24
    assert yi.table == jia.table


def test_long_scroll_counts_shared_reals_and_pairs_without_enumeration():
    batch = long_scroll()
    assert isinstance(batch, Reconciliation)
    assert batch.strategy == 'position-dp'
    assert batch.left_index is None and batch.right_index is None
    assert batch.left_printing_count == 4 ** 24
    assert batch.right_printing_count == 4 ** 24
    assert batch.shared_real_count == LONG_SHARED_COUNT
    assert batch.original_pair_count == LONG_PAIR_COUNT
    assert str(batch.shared_real_count) == LONG_SHARED_DECIMAL
    assert str(batch.original_pair_count) == LONG_PAIR_DECIMAL


def test_long_dp_functions_agree_with_closed_forms():
    left = long_jia_sheet()
    right = long_yi_sheet()
    assert count_shared_real_numbers(left, right) == 2 ** 24
    assert count_original_pairs(left, right) == 2 ** 72
    assert rc.count_admissible(left) == 4 ** 24


@pytest.mark.parametrize('query_tail,expected_first_tail', [
    ('I' * 24, '1' * 24),
    ('O' * 24, '0' * 24),
    ('0O1I' * 6, '0011' * 6),
    ('IIIIOOOO11110000' + 'IO' * 4, None),
])
def test_long_specified_tail_lookup_matches_short_style_first_print(
        query_tail, expected_first_tail):
    batch = long_scroll()
    result = batch.lookup(query_tail)
    assert len(query_tail) == 24
    assert result.query == '01' + query_tail
    assert result.left_first is not None and result.right_first is not None
    assert result.left_first == result.right_first
    assert len(result.left_first) == 26
    assert rc.decode_real(result.left_first) == result.real
    assert rc.decode_real(result.right_first) == result.real
    assert ulid.from_str(result.left_first).int == result.real
    if expected_first_tail is not None:
        assert result.left_first_region == expected_first_tail
        assert result.right_first_region == expected_first_tail


def test_long_lookup_for_mixed_alias_tail_uses_min_byte_glyph_per_alias_class():
    query_tail = 'O1I0' + ('OI' * 10)
    result = long_scroll().lookup(query_tail)
    assert result.real == rc.decode_real('01' + query_tail)
    assert result.left_first == '01' + '0110' + ('01' * 10)
    assert result.right_first == result.left_first
    assert result.left_query_admissible and result.right_query_admissible


def test_long_earliest_printing_is_byte_minimum_among_aliases():
    real = rc.decode_real('01' + 'I' * 24)
    first = earliest_printing(long_jia_sheet(), real)
    assert first == '01' + '1' * 24
    assert min(
        (label for label in ('01' + '1' * 24, '01' + 'I' * 24)),
        key=lambda value: value.encode('ascii'),
    ) == first


# ---------------------------------------------------------------------------
# Extra long scroll outside the determined ASCII right boundary
# ---------------------------------------------------------------------------

def test_extra_long_scroll_is_excluded_by_raw_boundary_despite_alias_overlap():
    evidence = long_excluded_evidence()
    excluded = evidence['excluded_sheet']
    assert excluded['raw_strings_beyond_right_bound'] is True
    assert excluded['admissible_printing_count_under_determined_window'] == 0
    assert excluded['admissible_printing_count_under_own_range'] == 3 ** 24
    assert excluded['alias_real_overlap_with_main_shared_set'] is True
    assert excluded['counted_in_long_batch'] is False

    extra = rc.long_excluded_sheet()
    main = long_jia_sheet()
    assert count_shared_real_numbers(main, extra) == 2 ** 24
    windowed = extra.with_range(main.lower, main.upper, main.region)
    assert rc.count_admissible(windowed) == 0


def test_raw_interval_filters_before_alias_canonicalization():
    sheet = make_sheet(
        'alias-trap',
        ['0'] * 25 + ['0o'],
        lower='0',
        upper='1',
        region=(25, 26),
    )
    assert rc.count_admissible(sheet) == 1
    assert rc.is_admissible_label(sheet, Z25 + '0')
    assert not rc.is_admissible_label(sheet, Z25 + 'o')
    assert earliest_printing(sheet, 0) == Z25 + '0'


# ---------------------------------------------------------------------------
# DP correctness against exhaustive enumeration
# ---------------------------------------------------------------------------

def _brute_counts(left, right):
    def index(sheet):
        counts = {}
        for combo in __import__('itertools').product(*sheet.alphabets):
            label = ''.join(chr(byte) for byte in combo)
            if not rc.is_admissible_label(sheet, label):
                continue
            real = rc.decode_real(label)
            counts[real] = counts.get(real, 0) + 1
        return counts

    left_index = index(left)
    right_index = index(right)
    shared = set(left_index) & set(right_index)
    pairs = sum(left_index[real] * right_index[real] for real in shared)
    return len(shared), pairs


def _small_asym_main():
    return make_sheet('asym-main', ['0', '1'] + ['0O1I'] * 3 + ['0'] * 21,
                      lower='0' * 3, upper='P' * 3, region=(2, 5))


def _small_asym_extra():
    return make_sheet('asym-extra', ['0', '1'] + ['ilo'] * 3 + ['0'] * 21,
                      lower='P' * 3, upper='z' * 3, region=(2, 5))


@pytest.mark.parametrize('left_factory,right_factory', [
    (short_jia_sheet, short_yi_sheet),
    (short_jia_sheet, short_yi_m_sheet),
    (short_jia_sheet, short_jia_sheet),
    (short_yi_sheet, short_yi_m_sheet),
    (_small_asym_main, _small_asym_extra),
])
def test_dp_counts_match_enumeration_for_canonical_sheets(left_factory, right_factory):
    left, right = left_factory(), right_factory()
    brute_shared, brute_pairs = _brute_counts(left, right)
    assert count_shared_real_numbers(left, right) == brute_shared
    assert count_original_pairs(left, right) == brute_pairs
    batch = reconcile(left, right)
    assert batch.shared_real_count == brute_shared
    assert batch.original_pair_count == brute_pairs


def test_dp_counts_match_enumeration_on_seeded_random_tiny_batches():
    rng = random.Random(62511)
    pools = ['01IO', '01Lo', '0O1I', '0123', 'ABC0', 'ilo', '0oIL']
    endpoint_chars = list('01AIOLMPpzQl')
    for _ in range(300):
        tail_len = rng.randint(1, 2)

        def make_random_sheet(name):
            table = ['0'] * (26 - tail_len)
            pool = rng.choice(pools)
            for _ in range(tail_len):
                size = rng.randint(1, min(4, len(pool)))
                table.append(''.join(rng.sample(pool, size)))
            lower_char = rng.choice(endpoint_chars)
            upper_char = rng.choice(endpoint_chars)
            if ord(upper_char) <= ord(lower_char):
                lower_char, upper_char = '0', 'P'
            return make_sheet(
                name,
                table,
                lower=lower_char * tail_len,
                upper=upper_char * tail_len,
                region=(26 - tail_len, 26),
            )

        left = make_random_sheet('random-a')
        right = make_random_sheet('random-b')
        brute_shared, brute_pairs = _brute_counts(left, right)
        assert count_shared_real_numbers(left, right) == brute_shared
        assert count_original_pairs(left, right) == brute_pairs


def test_earliest_printing_matches_sorted_enumeration_for_small_sheets():
    rng = random.Random(99)
    for _ in range(50):
        tail_len = rng.randint(1, 2)
        pool = rng.choice(['01IO', '01Lo', '0O1I', 'ilo'])
        table = ['0'] * (26 - tail_len)
        for _ in range(tail_len):
            table.append(pool)
        sheet = make_sheet('earliest', table, lower='0' * tail_len, upper='z' * tail_len,
                           region=(26 - tail_len, 26))
        index = rc._enumerate_index(sheet, 100000)
        for real, labels in index.items():
            assert earliest_printing(sheet, real) == min(labels)


# ---------------------------------------------------------------------------
# Report, CLI and resource bounds
# ---------------------------------------------------------------------------

def test_build_report_contains_all_oracles_as_json():
    report = build_report()
    text = report_to_json(report)
    parsed = json.loads(text)
    summary = parsed['summary']
    assert summary['short_shared_real_count'] == 2
    assert summary['short_original_pair_count'] == 6
    assert summary['short_alt_m_shared_real_count'] == 1
    assert summary['short_alt_m_original_pair_count'] == 4
    assert summary['long_shared_real_count'] == LONG_SHARED_COUNT
    assert summary['long_original_pair_count'] == LONG_PAIR_COUNT
    assert LONG_SHARED_DECIMAL in text
    assert LONG_PAIR_DECIMAL in text
    long_section = parsed['scenarios']['long']
    lookup = long_section['specified_tail_lookup']
    assert lookup['left_first_label'] == lookup['right_first_label']
    assert lookup['left_first_tail'] == '001100110011001100110011'
    assert parsed['scenarios']['short_yi_right_bound_m']['yi_earliest_tail_for_remaining_real'] == '1'


def test_cli_demo_prints_json_oracles(capsys):
    exit_code = rc.main(['demo'])
    assert exit_code == 0
    report = json.loads(capsys.readouterr().out)
    assert report['summary']['long_original_pair_count'] == LONG_PAIR_COUNT


def test_cli_without_arguments_defaults_to_demo(capsys):
    exit_code = rc.main([])
    assert exit_code == 0
    report = json.loads(capsys.readouterr().out)
    assert report['summary']['short_shared_real_count'] == 2
    assert report['summary']['long_shared_real_count'] == LONG_SHARED_COUNT


def test_cli_lookup_short_scenario(capsys):
    exit_code = rc.main(['lookup', '--scenario', 'short', '--query', 'O'])
    assert exit_code == 0
    result = json.loads(capsys.readouterr().out)
    assert result['real'] == 0
    assert result['left_first'] == ALL_ZERO
    assert result['right_first'] == Z25 + 'o'


def test_cli_demo_writes_report_file(tmp_path):
    output = tmp_path / 'report.json'
    exit_code = rc.main(['demo', '--output', str(output)])
    assert exit_code == 0
    report = json.loads(output.read_text(encoding='utf-8'))
    assert report['summary']['short_original_pair_count'] == 6


def test_cli_run_with_spec_file(tmp_path):
    spec = {
        'sheets': [
            {'name': 'A', 'table': ['0'] * 25 + ['01IO'], 'lower': '0', 'upper': 'P',
             'region': [25, 26]},
            {'name': 'B', 'table': ['0'] * 25 + ['01Lo'], 'lower': '1', 'upper': 'p',
             'region': [25, 26]},
        ],
        'pairs': [[0, 1]],
    }
    spec_path = tmp_path / 'batch.json'
    spec_path.write_text(json.dumps(spec), encoding='utf-8')
    output = tmp_path / 'result.json'
    assert rc.main(['run', str(spec_path), '--output', str(output)]) == 0
    result = json.loads(output.read_text(encoding='utf-8'))
    assert result['results'][0]['shared_real_count'] == 2
    assert result['results'][0]['original_pair_count'] == 6


def test_module_as_script_emits_giant_oracle(tmp_path):
    output = tmp_path / 'cli.json'
    completed = subprocess.run(
        [sys.executable, '-m', 'ulid.reconcile', 'demo', '--output', str(output)],
        cwd=rc.__file__.rsplit('/ulid/', 1)[0],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    text = output.read_text(encoding='utf-8')
    assert LONG_PAIR_DECIMAL in text


def test_long_computation_stays_well_within_128_mib():
    tracemalloc.start()
    try:
        batch = long_scroll()
        report = build_report()
        assert batch.shared_real_count == LONG_SHARED_COUNT
        assert report['summary']['long_original_pair_count'] == LONG_PAIR_COUNT
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 64 * 1024 * 1024


def test_compatibility_shims_and_aliases_share_the_implementation():
    import ulid.compare as compare_module
    import ulid.crosscheck as crosscheck_module
    import ulid.reconciliation as reconciliation_module

    assert compare_module.reconcile is rc.reconcile
    assert reconciliation_module.build_report is rc.build_report
    assert crosscheck_module.short_scroll is rc.short_scroll
    assert rc.compare_sheets is rc.reconcile
    assert rc.compare_batches is rc.reconcile
    assert rc.reconcile_batches is rc.reconcile
    assert rc.cross_check_stations is rc.reconcile
    assert rc.generate_report is rc.build_report
    assert rc.ReconcileReport is Reconciliation

    batch = compare_module.reconcile(short_jia_sheet(), short_yi_sheet())
    assert batch.shared_real_count == 2
    assert batch.original_pair_count == 6
    result = rc.lookup(batch, 'o')
    assert result.right_first == Z25 + 'o'
    assert reconciliation_module.lookup is rc.lookup


def test_reconcile_module_runs_as_a_direct_script(tmp_path):
    output = tmp_path / 'direct.json'
    script = rc.__file__
    completed = subprocess.run(
        [sys.executable, script, 'demo', '--output', str(output)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(output.read_text(encoding='utf-8'))
    assert report['summary']['short_alt_m_original_pair_count'] == 4
