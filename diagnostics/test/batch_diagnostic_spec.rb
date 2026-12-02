# frozen_string_literal: true

# GSB1109-PERSONAL-43903 诊断验证测试套件。
#
# 运行方式（仓库根目录或任意目录均可）：
#   ruby diagnostics/test/batch_diagnostic_spec.rb
# 或在任务运行时下：
#   bundle exec ruby diagnostics/test/batch_diagnostic_spec.rb
#
# 套件通过 EvidenceCollector 跑完整套诊断编排（约 20+ 个 SQLite 样本副本重放），
# 并对三态区分、保存点预检、提交边界延迟、最小冲突反查、保全与等价性做断言。

require 'minitest/autorun'
require 'json'
require 'rbconfig'
require_relative '../evidence_collector'

D = GsbBatchDiagnostic

class BatchReconcileDiagnosticSpec < Minitest::Test
  def self.evidence
    @evidence ||= D::EvidenceCollector.new(
      work_dir: File.join(D::DIAG_DIR, 'tmp', 'spec')
    ).collect
  end

  def evidence
    self.class.evidence
  end

  # 01 —— 运行环境：Sequel 与 SQLite 样本能力。
  def test_01_sequel_and_sqlite_are_available
    D.boot!
    assert_equal '5.110.0', Sequel.version
    assert_match(/^\d+\.\d+\.\d+$/, SQLite3::VERSION)
    db = D.connect(':memory:')
    begin
      version = D.sqlite_version(db)
      major, minor = version.split('.').map(&:to_i)
      assert(major > 3 || (major == 3 && minor >= 38),
             "SQLite #{version} 需要支持 json_object 与延迟外键")
      db.run('create table t(a)')
      db[:t].insert(a: 1)
      assert_equal 1, db[:t].count
    ensure
      db.disconnect
    end
  end

  # 02 —— 现有表：缓存规则与可正常读的基准账本。
  def test_02_cached_rules_and_baseline_ledger_are_readable
    session = evidence.session
    db = D.connect(session.seed_path)
    begin
      rules = D.table_rows(db, 'cached_import_rules')
      codes = rules.map { |r| r['rule_code'] }
      assert_includes codes, 'RULE-SHELF-COORD'
      assert_includes codes, 'RULE-SUMMARY-ORIGIN'
      assert_includes codes, 'RULE-QTY-POSITIVE'
      assert_includes codes, 'RULE-BASELINE-READ'
      payload = JSON.parse(rules.find { |r| r['rule_code'] == 'RULE-SUMMARY-ORIGIN' }['payload'])
      assert_equal D::TARGET_CONSTRAINT, payload['fk_constraint']

      ledger = D.table_rows(db, 'baseline_ledger')
      assert_equal 3, ledger.size
      assert_equal 147, ledger.sum { |r| r['opening_qty'] }
      assert ledger.all? { |r| r['summary_no'] && r['shelf_code'] }

      origins = D.table_rows(db, 'summary_origin_binding')
      assert_includes origins, { 'summary_no' => 'SUM-X', 'origin_shelf_code' => 'SH-ORIG',
                                'created_at' => '2026-11-20T08:05:00Z' }
    ensure
      db.disconnect
    end
  end

  # 03 —— 整批按真实顺序/外层规则复现批末外键失败。
  def test_03_canonical_batch_fails_at_commit_boundary
    c = evidence.canonical
    refute c.committed
    assert_equal :commit_boundary, c.phase
    assert_equal 'Sequel::ForeignKeyConstraintViolation', c.error_class
    assert_equal 'SQLite3::ConstraintException', c.wrapped_class
    assert_match(/FOREIGN KEY constraint failed/, c.error_message)
    assert_equal D::CANONICAL_ORDER, c.applied_doc_nos
    trace_text = c.runner_trace.messages.join("\n")
    assert_match(/BEGIN/, trace_text)
    assert_match(/PRAGMA defer_foreign_keys = ON/, trace_text)
    assert_match(/INSERT INTO `inventory_movement`/, trace_text)
    assert_match(/ROLLBACK/, trace_text)
  end

  # 04 —— 批末第一个（在整批中也是唯一）拒绝约束被自动点名。
  def test_04_first_rejected_constraint_is_summary_rewrite_origin_assoc
    c = evidence.canonical
    assert_equal [D::TARGET_CONSTRAINT], c.boundary_constraints
    finding = c.boundary_findings.first
    assert_equal 'summary_rewrite', finding.table
    assert_includes finding.coordinate, 'summary_no="SUM-X"'
    assert_includes finding.coordinate, 'from_shelf_code="SH-JIA"'
    assert_equal 'SH-JIA', finding.shelf_code
    assert_includes finding.detail, 'summary_origin_binding'
    # 映射回的是注册表中的逻辑约束名，而不是自动生成的物理名。
    refute_match(/^fk_summary_rewrite_summary_no_from_shelf_code$/, finding.constraint)
  end

  # 05 —— 反查最小冲突源单 = 甲 + 丙。
  def test_05_minimal_conflict_set_is_jia_and_bing
    analysis = evidence.analysis
    assert_equal D::TARGET_CONSTRAINT, analysis[:target_constraint]
    assert_equal [D::MINIMAL_CONFLICT_PAIR], analysis[:minimal_sets]
    # 任意单源都不含目标指纹：甲/乙是货架依赖失败，丙/丁合法。
    sweep = analysis[:sweep]
    refute sweep['SRC-JIA'].boundary_constraints.include?(D::TARGET_CONSTRAINT)
    refute sweep['SRC-YI'].boundary_constraints.include?(D::TARGET_CONSTRAINT)
    assert sweep['SRC-BING'].committed
    assert sweep['SRC-DING'].committed
    # 甲+乙 合写合法（循环货架依赖在提交边界消解）。
    assert sweep['SRC-JIA+SRC-YI'].committed
    # 甲+丙 即命中目标约束。
    assert sweep['SRC-JIA+SRC-BING'].target_hit?
  end

  # 06 —— 同事拿最小对重放得到同一类失败。
  def test_06_colleague_pair_replay_reproduces_same_failure_class
    p = evidence.pair_result
    refute p.committed
    assert_equal 'Sequel::ForeignKeyConstraintViolation', p.error_class
    assert p.target_hit?
    target = p.boundary_findings.find { |f| f.constraint == D::TARGET_CONSTRAINT }
    assert target
    assert_includes target.coordinate, 'SUM-X'
    assert_includes target.coordinate, 'SH-JIA'
    # 同一异常类别 + 同一约束指纹。
    assert_equal evidence.canonical.error_class, p.error_class
    assert_includes p.boundary_constraints, D::TARGET_CONSTRAINT
  end

  # 07 —— 丙单写合法且落账正确。
  def test_07_bing_alone_is_legal_and_writes_its_own_rows
    bing = evidence.analysis[:sweep]['SRC-BING']
    assert bing.committed, bing.error_message
    inv = bing.reader_snapshot['inventory_movement']
    assert_equal 2, inv.size
    assert_equal ['SRC-BING'], inv.map { |r| r['doc_no'] }.uniq
    summary_nos = bing.reader_snapshot['stock_summary'].map { |r| r['summary_no'] }.sort
    assert_equal ['SUM-BING', 'SUM-X'], summary_nos
    # 丙单写时对 SUM-X 的改写从原关联 SH-ORIG 出发，复合外键成立。
    rewrite = bing.reader_snapshot['summary_rewrite']
    sum_x_rewrite = rewrite.find { |r| r['summary_no'] == 'SUM-X' }
    assert_equal 'SH-ORIG', sum_x_rewrite['from_shelf_code']
    assert_equal 'SH-BING', sum_x_rewrite['to_shelf_code']
  end

  # 08 —— 丁是无关源单：单独合法，且不改变冲突指纹。
  def test_08_ding_is_unrelated_and_does_not_affect_evidence
    ding = evidence.analysis[:sweep]['SRC-DING']
    assert ding.committed
    inv = ding.reader_snapshot['inventory_movement']
    assert_equal [['SRC-DING', 'SH-DING', 'SUM-DING']],
                 inv.map { |r| [r['doc_no'], r['shelf_code'], r['summary_no']] }
    ding_summaries = ding.reader_snapshot['stock_summary']
      .select { |r| r['last_doc_no'] == 'SRC-DING' }
      .map { |r| r['summary_no'] }
    assert_equal ['SUM-DING'], ding_summaries
    assert_equal ['SH-DING'], ding.reader_snapshot['shelf'].map { |r| r['shelf_code'] }.reject { |c| c == 'SH-ORIG' }

    jyb = evidence.analysis[:sweep]['SRC-JIA+SRC-YI+SRC-BING']
    jybd = evidence.analysis[:sweep]['SRC-JIA+SRC-YI+SRC-BING+SRC-DING']
    assert_equal [D::TARGET_CONSTRAINT], jyb.boundary_constraints
    assert_equal jyb.boundary_constraints, jybd.boundary_constraints

    pair = evidence.analysis[:sweep]['SRC-JIA+SRC-BING']
    pair_ding = evidence.analysis[:sweep]['SRC-JIA+SRC-BING+SRC-DING']
    assert pair.target_hit? && pair_ding.target_hit?
    assert_equal pair.boundary_constraints.sort, pair_ding.boundary_constraints.sort
  end

  # 09/10 —— 延迟到真实提交边界的货架场景，发现项能指到具体仓行。
  def test_09_jia_alone_delayed_shelf_failure_points_to_sh_yi
    jia = evidence.analysis[:sweep]['SRC-JIA']
    refute jia.committed
    shelf_finding = jia.boundary_findings.find { |f| f.constraint == D::SHELF_DELAY_CONSTRAINT }
    assert shelf_finding
    assert_equal 'SH-YI', shelf_finding.shelf_code
    assert_includes shelf_finding.coordinate, 'inventory_movement.shelf_code="SH-YI"'
    # 候选值在提交前已由触发器产生（事务内快照可见 J-L2）。
    candidate = jia.candidate_snapshot['inventory_movement']
    assert candidate.any? { |r| r['doc_no'] == 'SRC-JIA' && r['shelf_code'] == 'SH-YI' }
  end

  def test_10_yi_alone_delayed_shelf_failure_points_to_sh_jia
    yi = evidence.analysis[:sweep]['SRC-YI']
    refute yi.committed
    shelf_finding = yi.boundary_findings.find { |f| f.constraint == D::SHELF_DELAY_CONSTRAINT }
    assert shelf_finding
    assert_equal 'SH-JIA', shelf_finding.shelf_code
    assert_includes shelf_finding.coordinate, 'inventory_movement.shelf_code="SH-JIA"'
  end

  # 11 —— 三态之一：SQL 没发出去（缓存规则写前拦截）。
  def test_11_not_sent_state_has_no_write_sql
    z = evidence.zero_result
    assert_equal :precheck_rejected, z.phase
    assert_equal 0, z.runner_trace.insert_count('inventory_movement')
    assert_equal 0, z.runner_trace.insert_count('source_doc')
    assert_equal 0, z.runner_trace.insert_count('shelf')
    assert z.runner_trace.messages.none? { |m| m =~ /INSERT/i }
    finding = z.precheck_findings.first
    assert_equal 'RULE-QTY-POSITIVE', finding.rule_code
    assert_includes finding.coordinate, 'SRC-PROBE-ZEROQTY'
  end

  # 12 —— 三态之二/之三：触发器候选仅事务内可见，提交后新读者才可见。
  def test_12_candidate_values_are_uncommitted_and_invisible_to_readers
    obs = evidence.watch_observation
    assert_equal 8, obs[:runner_movements]
    assert_equal 8, obs[:runner_candidate_events]
    assert_equal 5, obs[:runner_summaries]
    # 另开读者连接在 COMMIT 前看不到任何批次写入。
    assert_equal 0, obs[:watcher_source_docs]
    assert_equal 0, obs[:watcher_movements]
    assert_equal 0, obs[:watcher_candidate_events]
    # 但基准账面始终可读且保持原值。
    assert_equal 3, obs[:watcher_baseline_ledger]
    assert_equal 4, obs[:watcher_rules]
    assert_equal 'SH-ORIG', obs[:watcher_summary_x][:shelf_code]
    assert_equal 140, obs[:watcher_summary_x][:total_qty]

    plan = evidence.plan_result
    assert plan.committed
    reader = plan.reader_snapshot
    assert_equal 5, reader['inventory_movement'].size
    assert_equal 3, reader['stock_summary'].size
    assert reader['trigger_candidate_event'].size >= 5
  end

  # 13 —— 出错保全：原对账库校验和不变，失败副本回滚后与种子一致。
  def test_13_original_reconcile_db_and_reader_books_are_preserved
    report = evidence.report
    assert report['preservation']['seed_unchanged']
    assert report['preservation']['failed_replay_matches_seed']
    assert_equal report['seed']['checksum_before'], report['seed']['checksum_after']

    session = evidence.session
    db = D.connect(session.seed_path)
    begin
      # 原始对账库始终只有种子数据，没有任何批次源单/库存。
      assert_equal 0, D.table_rows(db, 'source_doc').size
      assert_equal 0, D.table_rows(db, 'inventory_movement').size
      assert_equal 3, D.table_rows(db, 'baseline_ledger').size
      assert_equal 4, D.table_rows(db, 'cached_import_rules').size
    ensure
      db.disconnect
    end

    watched = File.join(session.work_dir, 'replays', 'canonical_watched.db')
    checksum = D.connect(watched)
    begin
      assert_equal session.seed_checksum, D.logical_checksum(checksum)
    ensure
      checksum.disconnect
    end
  end

  # 14 —— 保存点内预检：指到缺失仓行 SH-GHOST，候选产生后回滚保存点。
  def test_14_savepoint_precheck_points_to_shelf_row_and_rolls_back
    probe = evidence.probe_report
    assert probe.rolled_back
    refute probe.ok?
    finding = probe.findings.first
    assert_equal 'RULE-SHELF-COORD', finding.rule_code
    assert_equal 'SH-GHOST', finding.shelf_code
    assert_includes finding.coordinate, 'shelf.shelf_code="SH-GHOST"'
    assert_equal 1, probe.candidate_movements.size
    assert_equal 1, probe.candidate_events.size
    assert_equal 0, evidence.report['savepoint_precheck_probe']['rows_visible_to_fresh_reader_after']

    reader = D.connect(evidence.probe_db_path)
    begin
      rows = D.table_rows(reader, 'inventory_movement')
      assert_equal 0, rows.count { |r| r['doc_no'] == 'SRC-PROBE-SHELF' }
      assert_equal 0, D.table_rows(reader, 'source_doc').count { |r| r['doc_no'] == 'SRC-PROBE-SHELF' }
    ensure
      reader.disconnect
    end
  end

  # 15 —— 保存点 SQL 边界本身可追踪：SAVEPOINT / ROLLBACK TO SAVEPOINT / 写入。
  def test_15_savepoint_sql_trace_shows_send_and_rollback_to_savepoint
    session = evidence.session
    path = File.join(session.work_dir, 'replays', 'spec_savepoint_trace.db')
    D.copy_sample(session.seed_path, path)
    trace = D::SqlTrace.new
    db = D.connect(path, tracer: trace)
    pipe = D::Pipeline.new(db)
    report = nil
    db.transaction do
      report = pipe.shelf_precheck_in_savepoint(D.probe_doc('SRC-PROBE-SHELF'))
    end
    assert report.rolled_back
    text = trace.messages.join("\n")
    assert_match(/SAVEPOINT autopoint_/, text)
    assert_match(/ROLLBACK TO SAVEPOINT autopoint_/, text)
    assert_equal 1, trace.insert_count('inventory_movement')
    db.disconnect
  end

  # 16 —— 甲乙联合受理计划与真正交库行级等价（含黄金账）。
  def test_16_joint_acceptance_plan_matches_real_warehouse_submission
    plan = evidence.plan_result
    ref = evidence.reference
    assert plan.committed
    assert ref.committed, ref.error&.message

    evidence.report['joint_acceptance_plan']['plan_vs_reference_table_equality'].each do |table, ok|
      assert ok, "计划与交库参考在 #{table} 上不一致"
    end
    evidence.report['joint_acceptance_plan']['plan_vs_golden_equality'].each do |table, ok|
      assert ok, "计划与黄金账在 #{table} 上不一致"
    end

    rows = plan.reader_snapshot
    assert_equal D::GoldenExpectations.inventory_movement,
                 D.normalize_rows(rows['inventory_movement'], 'movement_id')
    assert_equal D::GoldenExpectations.stock_summary,
                 D.normalize_rows(rows['stock_summary'], 'summary_no')
    assert_equal D::GoldenExpectations.summary_rewrite,
                 D.normalize_rows(rows['summary_rewrite'], 'rewrite_id')
    assert_equal D::GoldenExpectations.origin_bindings_after_jia_yi,
                 D.normalize_rows(rows['summary_origin_binding'], %w[summary_no origin_shelf_code])

    # 计划确实按两个源单各开保存点。
    trace_text = plan.runner_trace.messages.join("\n")
    assert_match(/SAVEPOINT/, trace_text)
    assert_match(/RELEASE SAVEPOINT/, trace_text)
  end

  # 17 —— 编排器内置检查全绿且证据 JSON 可落盘/可解析。
  def test_17_all_builtin_checks_pass_and_evidence_json_is_writable
    failed = evidence.checks.reject(&:ok)
    assert failed.empty?, failed.map { |c| "#{c.name}: #{c.detail}" }.join("\n")
    assert evidence.report['all_checks_passed']

    json_path = File.join(evidence.session.work_dir, 'evidence_report.json')
    File.write(json_path, JSON.pretty_generate(evidence.report))
    parsed = JSON.parse(File.read(json_path))
    assert parsed['all_checks_passed']
    assert_equal D::TARGET_CONSTRAINT, parsed['diagnosis']['target_constraint']
    assert_equal [['SRC-JIA', 'SRC-BING']], parsed['diagnosis']['minimal_sets']
  end

  # 18 —— 同事重放脚本作为独立入口可运行并复现同类失败（退出码 0=证据确认）。
  def test_18_colleague_replay_script_runs_and_reproduces_evidence
    script = File.join(D::DIAG_DIR, 'replay_minimal_conflict.rb')
    output = `#{RbConfig.ruby} #{script} 2>&1`
    status = $?
    assert_equal 0, status.exitstatus, "同事重放脚本退出码 #{status.exitstatus}: #{output}"
    assert_includes output, 'SRC-JIA'
    assert_includes output, 'SRC-BING'
    assert_includes output, D::TARGET_CONSTRAINT
    assert_includes output, '同一类批末外键失败'
    json = File.join(D::DEFAULT_TMP_DIR, 'colleague', 'colleague_evidence.json')
    assert File.exist?(json)
    data = JSON.parse(File.read(json))
    assert_equal false, data['committed']
    assert_equal 'Sequel::ForeignKeyConstraintViolation', data['error_class']
    assert_includes data['boundary_constraints'], D::TARGET_CONSTRAINT
  end
end
