# frozen_string_literal: true

require 'minitest/autorun'
require 'stringio'
require_relative '../lib/short_bibliography'
require 'tmpdir'
require 'fileutils'

class TestShortBibliography < Minitest::Test
  ROOT = File.expand_path('..', __dir__)
  EXAMPLES = File.join(ROOT, 'examples')

  def load_example(name)
    ShortBibliography.solve_json(File.read(File.join(EXAMPLES, name)))
  end

  def test_conventional_solver_facade
    input = {
      'records' => [{ 'id' => 'R1', 'group' => 'G', 'cost' => 1 }],
      'machines' => [{ 'id' => 'M', 'searches' => [
        { 'id' => 'Q', 'group' => 'G', 'fields' => {} }
      ] }]
    }
    report = ShortBibliography::Solver.new(input).solve
    assert_equal %w[R1], report['edition']['record_ids']
  end

  def test_public_api_returns_audit_report
    report = ShortBibliography.solve({
      'records' => [{ 'id' => 'R1', 'group' => 'G1', 'cost' => 1 }],
      'machines' => [{ 'id' => 'M1', 'searches' => [
        { 'id' => 'Q1', 'group' => 'G1', 'fields' => {} }
      ] }]
    })

    assert_equal 'complete', report['status']
    assert_equal ['R1'], report['edition']['record_ids']
    assert_equal 1, report['edition']['total_cost']
    assert_equal 1, report['verification'].size
    assert report['edition']['bibtex'].include?('@book')
    assert_kind_of String, JSON.generate(report)
  end

  def test_main_example_finds_optimal_shared_edition
    report = load_example('library_instance.json')

    assert_equal 'complete', report['status']
    assert_equal %w[R-A R-C R-D], report['edition']['record_ids']
    assert_equal 13, report['edition']['total_cost']
    assert report['optimization']['exact']
    assert_equal 13, report['optimization']['solver_lower_bound_at_root']

    by_search = report['verification'].to_h { |v| [v['search_id'], v] }
    assert_equal 'R-A', by_search['M1-G1']['original_first']
    assert_equal 'R-A', by_search['M1-G1']['edition_first']
    assert_equal 'satisfied', by_search['M1-G1']['lock_state']
    assert_equal 'L1', by_search['M1-G1']['lock_id']

    assert_equal 'R-B', by_search['M2-G1']['original_first']
    assert_equal 'R-C', by_search['M2-G1']['edition_first']
    assert by_search['M2-G1']['found']

    assert_equal ['R-D'], by_search['M3-G2']['original_hits']
    assert_equal 'R-D', by_search['M3-G2']['edition_first']
    assert by_search['M3-G2']['found']

    assert_equal [], report['blockers']
    assert_equal 'satisfied', report['locks'].first['state']
    assert_equal 'R-A', report['locks'].first['computed_first']
  end

  def test_substitution_between_two_machines_and_unique_result_on_third
    instance = {
      'groups' => [{ 'id' => 'G' }],
      'records' => [
        { 'id' => 'A', 'group' => 'G', 'order' => 0, 'cost' => 4,
          'fields' => { 'title' => '书', 'volume' => '卷一' } },
        { 'id' => 'B', 'group' => 'G', 'order' => 1, 'cost' => 6,
          'fields' => { 'title' => '书', 'volume' => '卷一', 'year' => '1990' } },
        { 'id' => 'C', 'group' => 'G', 'order' => 2, 'cost' => 2,
          'fields' => { 'title' => '书', 'year' => '1990' } },
        { 'id' => 'D', 'group' => 'G', 'order' => 3, 'cost' => 7,
          'fields' => { 'title' => '书', 'volume' => '卷一', 'year' => '2001' } }
      ],
      'machines' => [
        { 'id' => 'M1', 'searches' => [
          { 'id' => 'Q1', 'group' => 'G', 'fields' => { 'title' => '书', 'volume' => '卷一' } }
        ] },
        { 'id' => 'M2', 'searches' => [
          { 'id' => 'Q2', 'group' => 'G', 'fields' => { 'title' => '书', 'year' => '1990' } }
        ] },
        { 'id' => 'M3', 'searches' => [
          { 'id' => 'Q3', 'group' => 'G',
            'fields' => { 'title' => '书', 'volume' => '卷一', 'year' => '2001' } }
        ] }
      ],
      'locks' => [{ 'id' => 'L1', 'machine' => 'M1', 'group' => 'G', 'search' => 'Q1', 'record' => 'A' }]
    }

    report = ShortBibliography.solve(instance)
    assert_equal 'complete', report['status']
    assert_includes report['edition']['record_ids'], 'D'
    assert_includes report['edition']['record_ids'], 'A'
    assert_includes report['edition']['record_ids'], 'C'
    refute_includes report['edition']['record_ids'], 'B'
    assert_equal 13, report['edition']['total_cost']
    report['verification'].each { |v| assert v['found'], "#{v['search_id']} must remain findable" }
  end

  def test_shared_record_cost_paid_once
    req_count = 2
    cover = { 'S' => 0b11, 'A' => 0b01, 'B' => 0b10 }
    costs = { 'S' => 5, 'A' => 4, 'B' => 4 }
    result = ShortBibliography::ExactCover.solve(
      req_count, %w[S A B], cover, costs, [], []
    )

    assert_equal %w[S], result.selected
    assert_equal 5, result.cost
    assert result.exact
  end

  def test_lock_forces_record_and_keeps_it_first
    instance = {
      'records' => [
        { 'id' => 'FIRST', 'group' => 'G', 'order' => 0, 'cost' => 100,
          'fields' => { 't' => 'x' } },
        { 'id' => 'SECOND', 'group' => 'G', 'order' => 1, 'cost' => 1,
          'fields' => { 't' => 'x' } }
      ],
      'machines' => [{ 'id' => 'M', 'searches' => [
        { 'id' => 'Q', 'group' => 'G', 'fields' => { 't' => 'x' } }
      ] }],
      'locks' => [{ 'id' => 'L', 'machine' => 'M', 'group' => 'G', 'search' => 'Q', 'record' => 'FIRST' }]
    }

    report = ShortBibliography.solve(instance)
    assert_equal %w[FIRST], report['edition']['record_ids']
    lock_report = report['locks'].first
    assert_equal 'satisfied', lock_report['state']
    verification = report['verification'].first
    assert_equal 'FIRST', verification['edition_first']
    assert_equal 100, report['edition']['total_cost']
  end

  def test_blocking_signoff_is_reported_and_edition_still_opens
    report = load_example('blocked_instance.json')

    assert_equal 'blocked', report['status']
    assert_equal %w[X1], report['edition']['record_ids']
    assert_equal 1, report['edition']['total_cost']

    blocker = report['blockers'].first
    assert_equal 'L_A', blocker['lock_id']
    assert_equal 'joint_delivery_conflict', blocker['kind']
    assert_includes blocker['details'].join(' '), '唯一可查原件'

    report['verification'].each do |v|
      assert v['found'], "#{v['search_id']} must be reopenable in the delivered edition"
      assert_equal 'X1', v['edition_first']
    end

    locked = report['locks'].find { |l| l['id'] == 'L_A' }
    assert_equal 'blocked', locked['state']
    assert_equal 'X1', locked['computed_first']
    assert_equal %w[X1], locked['predecessor_ids']
  end

  def test_suspending_blocker_yields_complete_edition
    report = ShortBibliography.solve(
      JSON.parse(File.read(File.join(EXAMPLES, 'blocked_instance.json'))),
      suspend: ['L_A']
    )

    assert_equal 'complete', report['status']
    assert_equal %w[X1], report['edition']['record_ids']
    lock = report['locks'].find { |l| l['id'] == 'L_A' }
    assert_equal 'suspended', lock['state']
    assert_empty report['blockers']
  end

  def test_suspended_lock_is_not_forced
    instance = {
      'records' => [
        { 'id' => 'EXPENSIVE_LOCKED', 'group' => 'G', 'order' => 0, 'cost' => 99,
          'fields' => { 't' => 'x' } },
        { 'id' => 'CHEAP', 'group' => 'G', 'order' => 1, 'cost' => 2,
          'fields' => { 't' => 'x' } }
      ],
      'machines' => [{ 'id' => 'M', 'searches' => [
        { 'id' => 'Q', 'group' => 'G', 'fields' => { 't' => 'x' } }
      ] }],
      'locks' => [{ 'id' => 'L', 'machine' => 'M', 'group' => 'G', 'search' => 'Q',
                    'record' => 'EXPENSIVE_LOCKED' }],
      'suspended_locks' => ['L']
    }

    report = ShortBibliography.solve(instance)
    assert_equal 'complete', report['status']
    assert_equal %w[CHEAP], report['edition']['record_ids']
    assert_equal 'suspended', report['locks'].first['state']
  end

  def test_unfindable_group_is_listed_for_review
    instance = {
      'records' => [
        { 'id' => 'R1', 'group' => 'G1', 'order' => 0, 'cost' => 1,
          'fields' => { 'title' => '存在的书' } }
      ],
      'machines' => [
        { 'id' => 'M1', 'searches' => [
          { 'id' => 'Q1', 'group' => 'G1', 'fields' => { 'title' => '不存在的书' } }
        ] },
        { 'id' => 'M2', 'searches' => [
          { 'id' => 'Q2', 'group' => 'G1', 'fields' => { 'title' => '存在的书' } }
        ] }
      ]
    }

    report = ShortBibliography.solve(instance)
    assert_equal 'complete', report['status']
    unfindable = report['unfindable_groups']
    assert_equal 1, unfindable.size
    assert_equal 'M1', unfindable.first['machine_id']
    assert_equal 'G1', unfindable.first['group_id']
    assert_equal 'no_matching_original_record', unfindable.first['reason']
    assert_equal %w[R1], report['edition']['record_ids']
  end

  def test_unknown_lock_record_becomes_blocker_without_breaking_edition
    instance = {
      'records' => [
        { 'id' => 'R1', 'group' => 'G', 'order' => 0, 'cost' => 3,
          'fields' => { 't' => 'x' } }
      ],
      'machines' => [{ 'id' => 'M', 'searches' => [
        { 'id' => 'Q', 'group' => 'G', 'fields' => { 't' => 'x' } }
      ] }],
      'locks' => [{ 'id' => 'GHOST', 'machine' => 'M', 'group' => 'G', 'record' => 'MISSING' }]
    }

    report = ShortBibliography.solve(instance)
    assert_equal 'blocked', report['status']
    assert_equal 'invalid_signoff', report['blockers'].first['kind']
    assert_equal %w[R1], report['edition']['record_ids']
    assert report['verification'].first['found']
  end

  def test_unapproved_unique_candidate_is_reported
    instance = {
      'records' => [
        { 'id' => 'BAD', 'group' => 'G', 'order' => 0, 'cost' => 1, 'approved' => false,
          'fields' => { 't' => 'x' } },
        { 'id' => 'GOOD', 'group' => 'G', 'order' => 1, 'cost' => 2, 'approved' => true,
          'fields' => { 't' => 'x' } }
      ],
      'machines' => [{ 'id' => 'M', 'searches' => [
        { 'id' => 'Q', 'group' => 'G', 'fields' => { 't' => 'x' } }
      ] }]
    }

    report = ShortBibliography.solve(instance)
    assert_equal %w[GOOD], report['edition']['record_ids']
    assert report['unfindable_groups'].none? { |u| u['reason'] == 'no_approved_record' }

    instance['records'].last['approved'] = false
    report = ShortBibliography.solve(instance)
    assert_equal 'blocked', report['status']
    assert_includes report['unfindable_groups'].map { |u| u['reason'] }, 'no_approved_record'
    assert_empty report['edition']['record_ids']
  end

  def test_batch_sealed_volumes_are_frozen_and_preserved
    report = load_example('batch_instance.json')

    assert_equal 'complete', report['status']
    assert_equal %w[U1 S1 S2 N2], report['edition']['record_ids']
    assert_equal 16, report['edition']['total_cost']
    assert_equal %w[S1 S2 U1], report['batch']['sealed_record_ids']
    preserved = report['batch']['sealed_volumes_preserved']
    g1 = preserved.find { |p| p['group_id'] == 'G1' }
    assert_equal %w[S1 S2], g1['record_ids']
    g0 = preserved.find { |p| p['group_id'] == 'G0' }
    assert_equal %w[U1], g0['record_ids']

    g1_verification = report['verification'].find { |v| v['search_id'] == 'M1-G1' }
    assert_equal 'S1', g1_verification['edition_first']
    assert_equal 'satisfied', g1_verification['lock_state']
    g0_lock = report['locks'].find { |l| l['group_id'] == 'G0' }
    assert_equal 'satisfied', g0_lock['state']
    new_group = report['verification'].find { |v| v['search_id'] == 'M2-G2' }
    assert_equal 'N2', new_group['edition_first']
  end

  def test_new_earlier_record_in_sealed_group_cannot_swap_confirmed_first
    instance = {
      'records' => [
        { 'id' => 'NEW-EARLY', 'group' => 'G1', 'order' => 0, 'cost' => 1,
          'fields' => { 'title' => '旧志', 'year' => '1980' } }
      ],
      'sealed_volumes' => [{
        'id' => 'V1',
        'groups' => [{
          'group_id' => 'G1',
          'machine' => 'M1',
          'locked_record' => 'S1',
          'selected_record_ids' => ['S1'],
          'records' => [{ 'id' => 'S1', 'group' => 'G1', 'order' => 1, 'cost' => 5,
                          'fields' => { 'title' => '旧志', 'year' => '1980' } }]
        }]
      }],
      'machines' => [{ 'id' => 'M1', 'searches' => [
        { 'id' => 'M1-G1', 'group' => 'G1', 'fields' => { 'title' => '旧志', 'year' => '1980' } }
      ] }]
    }

    report = ShortBibliography.solve(instance)
    assert_equal 'complete', report['status']
    assert_equal %w[S1], report['edition']['record_ids']
    verification = report['verification'].first
    assert_equal 'S1', verification['edition_first']
    assert_equal 'satisfied', verification['lock_state']
  end

  def test_chinese_aliases_and_partial_field_matching
    instance = {
      '登记组' => [{ 'id' => 'Z1' }],
      '原件' => [
        { '编号' => '卷册甲', '登记组' => 'Z1', '次序' => 0, '出件费用' => 3,
          '题名' => '方志', '卷号' => '三' },
        { '编号' => '年份册乙', '登记组' => 'Z1', '次序' => 1, '出件费用' => 2,
          '题名' => '方志', '年份' => '1999' }
      ],
      '查阅机' => [
        { 'id' => '台甲', '检索任务' => [
          { 'id' => 'q1', '登记组' => 'Z1', '检索字段' => { '题名' => '方志', '卷号' => '三' } }
        ] },
        { 'id' => '台乙', '检索任务' => [
          { 'id' => 'q2', '登记组' => 'Z1', '检索字段' => { '题名' => '方志', '年份' => '1999' } }
        ] }
      ],
      '签单' => [{ '签单号' => 'D1', '查阅台' => '台甲', '登记组' => 'Z1',
                   '首条' => '卷册甲' }]
    }

    report = ShortBibliography.solve(instance)
    assert_equal 'complete', report['status']
    assert_equal %w[卷册甲 年份册乙], report['edition']['record_ids'].sort
    assert_equal 5, report['edition']['total_cost']
    assert_equal 'satisfied', report['verification'].first['lock_state']
  end

  def test_literal_counter_shape_machine_search_fields_per_group
    instance = {
      '原件' => [
        { 'id' => 'V1', '登记组' => 'G', '次序' => 0, '出件费用' => 5,
          '题名' => '同题书', '卷号' => '壹' },
        { 'id' => 'Y1', '登记组' => 'G', '次序' => 1, '出件费用' => 2,
          '题名' => '同题书', '年份' => '2002' }
      ],
      '查阅机' => [
        { 'id' => 'M-old', '检索字段' => { '题名' => '同题书', '卷号' => '壹' } },
        { 'id' => 'M-new', '检索字段' => { '题名' => '同题书', '年份' => '2002' } }
      ],
      '签单' => [{ 'id' => 'G-LOCK', '登记组' => 'G', '首条' => 'V1' }]
    }

    report = ShortBibliography.solve(instance)
    assert_equal 'complete', report['status']
    assert_equal %w[V1 Y1], report['edition']['record_ids'].sort
    group_lock = report['locks'].find { |l| l['id'] == 'G-LOCK' }
    assert_equal 'satisfied', group_lock['state']
    assert_equal 'V1', group_lock['computed_first']
    verification = report['verification'].to_h { |v| [v['machine_id'], v] }
    assert_equal 'V1', verification['M-old']['edition_first']
    assert_equal 'Y1', verification['M-new']['edition_first']
  end

  def test_explicit_match_lists_are_honored
    instance = {
      'records' => [
        { 'id' => 'R1', 'group' => 'G', 'order' => 0, 'cost' => 1 },
        { 'id' => 'R2', 'group' => 'G', 'order' => 1, 'cost' => 1 }
      ],
      'machines' => [{ 'id' => 'M', 'searches' => [
        { 'id' => 'Q', 'group' => 'G', 'matches' => ['R2'] }
      ] }]
    }

    report = ShortBibliography.solve(instance)
    assert_equal %w[R2], report['edition']['record_ids']
    assert_equal ['R2'], report['verification'].first['original_hits']
  end

  def test_numeric_normalization_treats_leading_zero_volume_as_equal
    matcher = ShortBibliography::Matcher.new(normalization: 'smart')
    assert matcher.match?('03', 'eq', 3)
    assert matcher.match?('1990', 'eq', '1990')
    refute matcher.match?('卷三', 'eq', '卷一')
  end

  def test_bibtex_rendering_escapes_special_characters
    bib = ShortBibliography::Bibtex.render([{
      'id' => 'weird/id', 'type' => 'article',
      'fields' => { 'title' => '100% & #{x}', 'note' => 'a_b c\\d' }
    }])
    assert_includes bib, '@article{weird_id,'
    assert_includes bib, '100\% \& \#\{x\}'
    assert_includes bib, 'a\_b c\\\\d'
  end

  def test_cli_writes_json_and_bibtex_and_runs_from_root_entry
    Dir.mktmpdir do |dir|
      input = File.join(dir, 'in.json')
      out = File.join(dir, 'out.json')
      bib = File.join(dir, 'out.bib')
      File.write(input, JSON.generate({
        'records' => [{ 'id' => 'R1', 'group' => 'G', 'cost' => 2,
                        'fields' => { 'title' => 'T' } }],
        'machines' => [{ 'id' => 'M', 'searches' => [
          { 'id' => 'Q', 'group' => 'G', 'fields' => { 'title' => 'T' } }
        ] }]
      }))

      status = ShortBibliography.cli([input, '--out', out, '--bibtex', bib])
      assert_equal 0, status
      report = JSON.parse(File.read(out))
      assert_equal %w[R1], report['edition']['record_ids']
      assert File.exist?(bib)
      assert_includes File.read(bib), '@book'

      root_ok = system('ruby', File.join(ROOT, 'solution.rb'), input, '--out', out)
      assert root_ok
      assert_equal 0, $?.exitstatus
    end
  end

  def test_cli_stdin_mode
    Dir.mktmpdir do |dir|
      out = File.join(dir, 'out.json')
      original_stdin = $stdin
      $stdin = StringIO.new(JSON.generate({
        'records' => [{ 'id' => 'R1', 'group' => 'G', 'cost' => 0,
                        'fields' => { 'title' => 'T' } }],
        'machines' => [{ 'id' => 'M', 'searches' => [
          { 'id' => 'Q', 'group' => 'G', 'fields' => { 'title' => 'T' } }
        ] }]
      }))
      begin
        assert_equal 0, ShortBibliography.cli(['-', '--out', out])
        report = JSON.parse(File.read(out))
        assert_equal %w[R1], report['edition']['record_ids']
      ensure
        $stdin = original_stdin
      end
    end
  end

  def test_deterministic_selection_for_equal_costs
    instance = {
      'records' => [
        { 'id' => 'A', 'group' => 'G', 'order' => 0, 'cost' => 3 },
        { 'id' => 'B', 'group' => 'G', 'order' => 1, 'cost' => 3 }
      ],
      'machines' => [{ 'id' => 'M', 'searches' => [
        { 'id' => 'Q', 'group' => 'G', 'fields' => {} }
      ] }]
    }
    first = ShortBibliography.solve(instance)['edition']['record_ids']
    second = ShortBibliography.solve(instance)['edition']['record_ids']
    assert_equal first, second
  end

  def test_solver_matches_brute_force_on_random_instances
    rng = Random.new(62446)
    250.times do |case_index|
      req_count = 1 + rng.rand(6)
      record_count = 1 + rng.rand(12)
      ids = record_count.times.map { |i| "R#{i}" }
      cover = {}
      costs = {}
      ids.each do |id|
        mask = 0
        req_count.times { |u| mask |= (1 << u) if rng.rand(2).zero? }
        mask = 1 << rng.rand(req_count) if mask.zero?
        cover[id] = mask
        costs[id] = rng.rand(0..9)
      end

      forced = []
      forbidden = []
      ids.shuffle(random: rng).each do |id|
        roll = rng.rand
        if roll < 0.15
          forced << id
        elsif roll < 0.30
          forbidden << id
        end
      end
      forced &= ids
      forbidden &= ids - forced

      result = ShortBibliography::ExactCover.solve(
        req_count, ids, cover, costs, forced, forbidden, node_limit: 1_000_000
      )
      next if result.nil?

      assert result.exact, "case #{case_index}: solver did not finish exactly"
      selected = result.selected
      selected_mask = selected.reduce(0) { |m, id| m | cover[id] }
      assert_equal full_mask(req_count), selected_mask,
                   "case #{case_index}: not all requirements covered"
      forced.each { |id| assert_includes selected, id }
      forbidden.each { |id| refute_includes selected, id }

      eligible = ids - forced - forbidden
      optimum = nil
      (0...(1 << eligible.size)).each do |subset_bits|
        subset = eligible.each_with_index.select { |_, i| (subset_bits >> i & 1) == 1 }.map(&:first)
        chosen = forced + subset
        mask = chosen.reduce(0) { |m, id| m | cover[id] }
        next unless mask == full_mask(req_count)

        cost = chosen.sum { |id| costs[id] }
        optimum = cost if optimum.nil? || cost < optimum
      end
      assert_equal optimum, result.cost,
                   "case #{case_index}: solver cost #{result.cost} != brute optimum #{optimum}"
    end
  end

  def test_solver_exact_on_medium_dense_instance
    req_count = 12
    record_count = 28
    rng = Random.new(777)
    ids = record_count.times.map { |i| "M#{i}" }
    cover = {}
    costs = {}
    ids.each do |id|
      mask = 0
      req_count.times { |u| mask |= (1 << u) if rng.rand(3).zero? }
      req_count.times { |u| mask |= (1 << u) if rng.rand(8).zero? }
      mask |= 1 << rng.rand(req_count)
      cover[id] = mask
      costs[id] = 1 + rng.rand(20)
    end

    result = ShortBibliography::ExactCover.solve(req_count, ids, cover, costs, [], [])
    assert result
    assert result.exact
    selected_mask = result.selected.reduce(0) { |m, id| m | cover[id] }
    assert_equal (1 << req_count) - 1, selected_mask

    dp = Array.new(1 << req_count) { nil }
    dp[0] = 0
    ids.each do |id|
      new_dp = dp.dup
      (0...(1 << req_count)).each do |mask|
        next if dp[mask].nil?

        candidate = dp[mask] + costs[id]
        merged = mask | cover[id]
        new_dp[merged] = candidate if new_dp[merged].nil? || candidate < new_dp[merged]
      end
      dp = new_dp
    end
    assert_equal dp[(1 << req_count) - 1], result.cost
  end

  private

  def full_mask(req_count)
    (1 << req_count) - 1
  end
end
