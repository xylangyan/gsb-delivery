# frozen_string_literal: true

require_relative 'batch_diagnostic'

module GsbBatchDiagnostic
  # 一次性编排完整诊断验证，产出：
  #   report  —— 可 JSON 序列化的证据哈希（供 CLI 落盘 evidence_report.json）
  #   checks  —— 关键不变量检查（CLI 据此决定退出码，spec 据此断言）
  #   以及若干原始重放结果对象，供细粒度测试直接使用。
  class EvidenceCollector
    Check = Struct.new(:name, :ok, :detail, keyword_init: true)
    Evidence = Struct.new(:report, :checks, :session, :canonical, :analysis,
                          :pair_result, :plan_result, :reference,
                          :probe_report, :probe_db_path, :zero_result,
                          :watch_observation, keyword_init: true)

    D = GsbBatchDiagnostic

    def initialize(work_dir: File.join(DEFAULT_TMP_DIR, 'run'))
      @work_dir = work_dir
    end

    def collect
      D.boot!
      session = DiagnosisSession.new(work_dir: @work_dir)
      seed_before = session.seed_checksum
      seed_snapshot = read_seed_snapshot(session)

      # 1) 整批原样复现（带事务内读者观察回调）。
      watch_path = File.join(session.work_dir, 'replays', 'canonical_watched.db')
      D.copy_sample(session.seed_path, watch_path)
      watch_runner = BatchRunner.new(watch_path)
      observation = {}
      watcher = D.connect(watch_path)
      watch_callback = lambda do |db, _result|
        observation[:runner_movements] = D.table_rows(db, 'inventory_movement').size
        observation[:runner_candidate_events] = D.table_rows(db, 'trigger_candidate_event').size
        observation[:runner_summaries] = D.table_rows(db, 'stock_summary').size
        observation[:watcher_source_docs] = D.table_rows(watcher, 'source_doc').size
        observation[:watcher_movements] = D.table_rows(watcher, 'inventory_movement').size
        observation[:watcher_candidate_events] = D.table_rows(watcher, 'trigger_candidate_event').size
        observation[:watcher_baseline_ledger] = D.table_rows(watcher, 'baseline_ledger').size
        observation[:watcher_summary_x] = watcher[:stock_summary].where(summary_no: 'SUM-X').first
        observation[:watcher_rules] = D.table_rows(watcher, 'cached_import_rules').size
      end
      canonical = watch_runner.run(D.canonical_docs(CANONICAL_ORDER), inside_tx: watch_callback)
      watcher.disconnect
      watch_runner.close

      # 2) 全子集扫描 + 最小冲突反查。
      sweep = session.sweep
      analysis = session.minimal_conflict_analysis(sweep)

      # 3) 同事最小冲突对重放（甲+丙）。
      pair_result = session.replay(MINIMAL_CONFLICT_PAIR, name: 'colleague_minimal_jiabing')
      pair_target = pair_result.boundary_findings.find { |f| f.constraint == TARGET_CONSTRAINT }

      # 4) 丙/丁与无关性证据。
      bing_alone = sweep['SRC-BING']
      ding_alone = sweep['SRC-DING']
      pair_ding = sweep['SRC-JIA+SRC-BING+SRC-DING']
      jyb = sweep['SRC-JIA+SRC-YI+SRC-BING']
      jybd = sweep['SRC-JIA+SRC-YI+SRC-BING+SRC-DING']

      # 5) 甲乙联合受理计划 + 独立交库参考 + 黄金账。
      plan_result = session.run_joint_jiayi_plan
      reference = session.run_warehouse_reference_jiayi
      equiv_tables = %w[inventory_movement stock_summary summary_rewrite
                        summary_origin_binding shelf source_doc]
      table_keys = {
        'inventory_movement' => 'movement_id',
        'stock_summary' => 'summary_no',
        'summary_rewrite' => 'rewrite_id',
        'summary_origin_binding' => %w[summary_no origin_shelf_code],
        'shelf' => 'shelf_code',
        'source_doc' => 'doc_no'
      }
      plan_vs_ref = equiv_tables.to_h do |t|
        [t, D.rows_equal?(plan_result.reader_snapshot[t], reference.snapshot[t], table_keys[t])]
      end
      golden_checks = {
        'inventory_movement' => D.rows_equal?(plan_result.reader_snapshot['inventory_movement'],
                                               GoldenExpectations.inventory_movement, 'movement_id'),
        'stock_summary' => D.rows_equal?(plan_result.reader_snapshot['stock_summary'],
                                         GoldenExpectations.stock_summary, 'summary_no'),
        'summary_rewrite' => D.rows_equal?(plan_result.reader_snapshot['summary_rewrite'],
                                           GoldenExpectations.summary_rewrite, 'rewrite_id'),
        'summary_origin_binding' => D.rows_equal?(plan_result.reader_snapshot['summary_origin_binding'],
                                                  GoldenExpectations.origin_bindings_after_jia_yi,
                                                  %w[summary_no origin_shelf_code])
      }

      # 6) 保存点内仓行预检探针（SH-GHOST）。
      probe_path = File.join(session.work_dir, 'replays', 'probe_savepoint_shelf.db')
      D.copy_sample(session.seed_path, probe_path)
      probe_db = D.connect(probe_path)
      probe_pipeline = Pipeline.new(probe_db)
      probe_doc = D.probe_doc('SRC-PROBE-SHELF')
      probe_report = nil
      probe_db.transaction do
        probe_report = probe_pipeline.shelf_precheck_in_savepoint(probe_doc)
      end
      probe_fresh = D.connect(probe_path)
      probe_committed_rows = D.table_rows(probe_fresh, 'inventory_movement')
        .count { |r| r['doc_no'] == 'SRC-PROBE-SHELF' }
      probe_fresh.disconnect
      probe_db.disconnect

      # 7) SQL 未发出探针（零数量缓存规则拦截）。
      zero_path = File.join(session.work_dir, 'replays', 'probe_zero_qty.db')
      D.copy_sample(session.seed_path, zero_path)
      zero_runner = BatchRunner.new(zero_path)
      zero_result = zero_runner.run([D.probe_doc('SRC-PROBE-ZEROQTY')])
      zero_insert_counts = {
        'inventory_movement' => zero_result.runner_trace.insert_count('inventory_movement'),
        'source_doc' => zero_result.runner_trace.insert_count('source_doc'),
        'shelf' => zero_result.runner_trace.insert_count('shelf')
      }
      zero_runner.close

      # 8) 保全核对。
      seed_after = session.seed_checksum_now
      watched_checksum = checksum_path(watch_path)

      checks = build_checks(
        canonical: canonical, analysis: analysis, pair_result: pair_result,
        pair_target: pair_target, bing_alone: bing_alone, ding_alone: ding_alone,
        pair_ding: pair_ding, jyb: jyb, jybd: jybd, observation: observation,
        seed_before: seed_before, seed_after: seed_after, watched_checksum: watched_checksum,
        plan_result: plan_result, reference: reference, plan_vs_ref: plan_vs_ref,
        golden_checks: golden_checks, probe_report: probe_report,
        probe_committed_rows: probe_committed_rows, zero_result: zero_result,
        zero_insert_counts: zero_insert_counts
      )

      report = build_report(
        session: session, seed_before: seed_before, seed_after: seed_after,
        seed_snapshot: seed_snapshot, canonical: canonical, analysis: analysis, sweep: sweep,
        pair_result: pair_result, pair_target: pair_target,
        observation: observation, plan_result: plan_result, reference: reference,
        plan_vs_ref: plan_vs_ref, golden_checks: golden_checks,
        probe_report: probe_report, probe_committed_rows: probe_committed_rows,
        zero_result: zero_result, zero_insert_counts: zero_insert_counts,
        checks: checks, watched_checksum: watched_checksum
      )

      Evidence.new(report: report, checks: checks, session: session, canonical: canonical,
                   analysis: analysis, pair_result: pair_result, plan_result: plan_result,
                   reference: reference, probe_report: probe_report, probe_db_path: probe_path,
                   zero_result: zero_result, watch_observation: observation)
    end

    private

    def read_seed_snapshot(session)
      db = D.connect(session.seed_path)
      begin
        BUSINESS_TABLES.each_with_object({}) { |t, h| h[t] = D.table_rows(db, t) }
      ensure
        db.disconnect
      end
    end

    def checksum_path(path)
      db = D.connect(path)
      begin
        D.logical_checksum(db)
      ensure
        db.disconnect
      end
    end

    def build_checks(ctx)
      c = []
      add = ->(name, ok, detail = '') { c << Check.new(name: name, ok: !!ok, detail: detail) }

      add.call('整批按 canonical 顺序在提交边界报外键错',
               !ctx[:canonical].committed && ctx[:canonical].phase == :commit_boundary &&
                 ctx[:canonical].error_class == 'Sequel::ForeignKeyConstraintViolation',
               "#{ctx[:canonical].error_class}: #{ctx[:canonical].error_message}")

      add.call('批末首个且唯一拒绝约束是 fk_summary_rewrite_origin_assoc',
               ctx[:canonical].boundary_constraints == [TARGET_CONSTRAINT],
               ctx[:canonical].boundary_constraints.inspect)

      add.call('反查最小冲突源单为 甲(SRC-JIA)+丙(SRC-BING)',
               ctx[:analysis][:minimal_sets] == [MINIMAL_CONFLICT_PAIR],
               ctx[:analysis][:minimal_sets].inspect)

      add.call('同事重放甲+丙得到同一类批末外键失败且命中同一约束',
               !ctx[:pair_result].committed && ctx[:pair_result].target_hit? &&
                 ctx[:pair_target]&.coordinate&.include?('SUM-X') &&
                 ctx[:pair_target]&.coordinate&.include?('SH-JIA'),
               ctx[:pair_target]&.coordinate)

      add.call('丙单写合法', ctx[:bing_alone].committed, ctx[:bing_alone].summary.to_json)
      add.call('丁单写合法（无关源单）', ctx[:ding_alone].committed,
               "SRC-DING committed=#{ctx[:ding_alone].committed}")
      add.call('甲乙合写合法（互相提供货架的延迟依赖被提交边界消解）',
               ctx[:analysis][:sweep]['SRC-JIA+SRC-YI'].committed,
               'SRC-JIA+SRC-YI committed')

      jia = ctx[:analysis][:sweep]['SRC-JIA']
      jia_shelf = jia.boundary_findings.find { |f| f.constraint == SHELF_DELAY_CONSTRAINT }
      add.call('甲单写的延迟货架失败能指到乙的仓行 SH-YI',
               !jia.committed && jia_shelf&.shelf_code == 'SH-YI',
               jia_shelf&.coordinate)

      yi = ctx[:analysis][:sweep]['SRC-YI']
      yi_shelf = yi.boundary_findings.find { |f| f.constraint == SHELF_DELAY_CONSTRAINT }
      add.call('乙单写的延迟货架失败能指到甲的仓行 SH-JIA',
               !yi.committed && yi_shelf&.shelf_code == 'SH-JIA',
               yi_shelf&.coordinate)

      add.call('无关丁不改变证据：甲乙丙与甲乙丙丁约束指纹相同',
               ctx[:jyb].boundary_constraints == [TARGET_CONSTRAINT] &&
                 ctx[:jybd].boundary_constraints == [TARGET_CONSTRAINT],
               "#{ctx[:jyb].boundary_constraints.inspect} vs #{ctx[:jybd].boundary_constraints.inspect}")
      add.call('无关丁不改变最小冲突对指纹：甲丙与甲丙丁都命中目标约束',
               ctx[:pair_result].target_hit? && ctx[:pair_ding].boundary_constraints.include?(TARGET_CONSTRAINT),
               ctx[:pair_ding].boundary_constraints.inspect)

      obs = ctx[:observation]
      add.call('三态-候选值：同一连接事务内可见 8 笔库存与 8 条触发器候选',
               obs[:runner_movements] == 8 && obs[:runner_candidate_events] == 8,
               obs.inspect)
      add.call('三态-未提交不可见：读者连接在提交前看不到任何源单/库存/候选',
               obs[:watcher_source_docs] == 0 && obs[:watcher_movements] == 0 &&
                 obs[:watcher_candidate_events] == 0,
               obs.inspect)
      add.call('三态-读者可见基准账面：基准账本 3 行与 SUM-X 原始关联保持可读',
               obs[:watcher_baseline_ledger] == 3 &&
                 obs[:watcher_summary_x]&.[](:shelf_code) == 'SH-ORIG' &&
                 obs[:watcher_rules] == 4,
               obs[:watcher_summary_x].inspect)

      add.call('三态-SQL 未发出：零数量探针在写库前被缓存规则拦截，无任何写 SQL',
               ctx[:zero_result].phase == :precheck_rejected &&
                 ctx[:zero_insert_counts].values.all? { |n| n == 0 },
               "#{ctx[:zero_result].phase} #{ctx[:zero_insert_counts].inspect}")

      add.call('三态-真正提交：甲乙联合计划提交后新连接可见 5 笔库存/3 条汇总',
               ctx[:plan_result].committed &&
                 ctx[:plan_result].reader_snapshot['inventory_movement'].size == 5 &&
                 ctx[:plan_result].reader_snapshot['stock_summary'].size == 3,
               "committed=#{ctx[:plan_result].committed}")

      add.call('出错保全：原始对账库逻辑校验和在全部重放后不变',
               ctx[:seed_before] == ctx[:seed_after],
               "#{ctx[:seed_before][0, 12]} -> #{ctx[:seed_after][0, 12]}")
      add.call('出错保全：失败批次副本回滚后与种子库逻辑账面完全一致',
               ctx[:watched_checksum] == ctx[:seed_before],
               "#{ctx[:watched_checksum][0, 12]} vs #{ctx[:seed_before][0, 12]}")

      probe = ctx[:probe_report]
      pf = probe&.findings&.first
      add.call('保存点内预检用例指到缺失仓行 SH-GHOST 并回滚保存点',
               probe && probe.rolled_back && !probe.ok? &&
                 pf&.shelf_code == 'SH-GHOST' && pf&.coordinate&.include?('SH-GHOST') &&
                 probe.candidate_movements.size == 1 && probe.candidate_events.size == 1,
               pf&.message)
      add.call('保存点回滚后探针行未提交，新读者连接可见 0 行',
               ctx[:probe_committed_rows] == 0,
               "probe committed rows=#{ctx[:probe_committed_rows]}")

      add.call('受理计划等价：甲乙联合计划与独立真正交库在六张表上行级一致',
               ctx[:plan_vs_ref].all? { |_t, ok| ok } && ctx[:reference].committed,
               ctx[:plan_vs_ref].inspect)
      add.call('受理计划等价：汇总/库存/改写/原始关联与黄金账逐行相同',
               ctx[:golden_checks].all? { |_t, ok| ok },
               ctx[:golden_checks].inspect)

      c
    end

    def build_report(session:, seed_before:, seed_after:, seed_snapshot:, canonical:,
                     analysis:, sweep:, pair_result:, pair_target:, observation:,
                     plan_result:, reference:, plan_vs_ref:, golden_checks:,
                     probe_report:, probe_committed_rows:, zero_result:,
                     zero_insert_counts:, checks:, watched_checksum:)
      {
        'tool' => 'gsb-batch-reconcile-diagnostic',
        'generated_at' => Time.now.utc.iso8601,
        'environment' => {
          'ruby' => RUBY_VERSION,
          'ruby_platform' => RUBY_PLATFORM,
          'sequel' => Sequel.version,
          'sqlite3_gem' => SQLite3::VERSION,
          'sqlite_library' => session.seed_sqlite_version
        },
        'paths' => {
          'work_dir' => session.work_dir,
          'seed_reconcile_db' => session.seed_path,
          'evidence_json' => File.join(session.work_dir, 'evidence_report.json')
        },
        'seed' => {
          'checksum_before' => seed_before,
          'checksum_after' => seed_after,
          'cached_rules_count' => seed_snapshot['cached_import_rules'].size,
          'baseline_ledger_count' => seed_snapshot['baseline_ledger'].size,
          'shelf_count' => seed_snapshot['shelf'].size
        },
        'canonical_full_batch' => canonical.summary.merge(
          'trace_write_counts' => trace_write_counts(canonical.runner_trace),
          'candidate_counts_inside_tx' => canonical.candidate_snapshot.transform_values(&:size),
          'reader_counts_after' => canonical.reader_snapshot.transform_values(&:size),
          'findings' => canonical.boundary_findings.map { |f| finding_hash(f) }
        ),
        'diagnosis' => {
          'offending_source_docs_minimal_pair' => MINIMAL_CONFLICT_PAIR.map do |no|
            { 'doc_no' => no, 'label' => GsbBatchDiagnostic.fixtures['labels'][no] }
          end,
          'target_constraint' => analysis[:target_constraint],
          'minimal_sets' => analysis[:minimal_sets],
          'exact_single_constraint_sets' => analysis[:exact_fingerprint_sets],
          'first_rejected_constraint_at_batch_end' => canonical.boundary_constraints.first,
          'tables_actually_written_or_merged' => written_tables(canonical),
          'pair_replay' => pair_result.summary.merge(
            'target_finding' => pair_target ? finding_hash(pair_target) : nil
          )
        },
        'subset_sweep' => sweep.map { |key, r| [key, r.summary.merge('constraints' => r.boundary_constraints)] }.to_h,
        'three_state_evidence' => {
          'sql_not_sent_zero_qty' => {
            'phase' => zero_result.phase,
            'insert_counts' => zero_insert_counts,
            'findings' => zero_result.precheck_findings.map(&:message)
          },
          'trigger_candidates_inside_tx' => observation,
          'committed_visible_to_new_reader' => {
            'plan' => plan_result.summary,
            'reader_counts' => plan_result.reader_snapshot.transform_values(&:size)
          }
        },
        'preservation' => {
          'seed_checksum_before' => seed_before,
          'seed_checksum_after' => seed_after,
          'seed_unchanged' => seed_before == seed_after,
          'failed_replay_checksum' => watched_checksum,
          'failed_replay_matches_seed' => watched_checksum == seed_before
        },
        'savepoint_precheck_probe' => {
          'doc_no' => probe_report.doc['doc_no'],
          'rolled_back' => probe_report.rolled_back,
          'findings' => probe_report.findings.map(&:message),
          'candidate_movements_inside_savepoint' => probe_report.candidate_movements.size,
          'candidate_events_inside_savepoint' => probe_report.candidate_events.size,
          'rows_visible_to_fresh_reader_after' => probe_committed_rows
        },
        'joint_acceptance_plan' => {
          'unit_docs' => JOINT_ACCEPT_PAIR,
          'plan_committed' => plan_result.committed,
          'reference_committed' => reference.committed,
          'plan_vs_reference_table_equality' => plan_vs_ref,
          'plan_vs_golden_equality' => golden_checks,
          'plan_inventory_rows' => plan_result.reader_snapshot['inventory_movement'],
          'plan_summary_rows' => plan_result.reader_snapshot['stock_summary']
        },
        'checks' => checks.map { |c| { 'name' => c.name, 'ok' => c.ok, 'detail' => c.detail.to_s } },
        'all_checks_passed' => checks.all?(&:ok)
      }
    end

    def finding_hash(f)
      {
        'constraint' => f.constraint,
        'rule_code' => f.rule_code,
        'table' => f.table,
        'column' => f.column,
        'coordinate' => f.coordinate,
        'shelf_code' => f.shelf_code,
        'detail' => f.detail
      }
    end

    def trace_write_counts(trace)
      return {} unless trace
      %w[source_doc shelf inventory_movement stock_summary summary_rewrite
         summary_origin_binding trigger_candidate_event].each_with_object({}) do |t, h|
        h[t] = trace.insert_count(t)
      end
    end

    def written_tables(result)
      counts = result.candidate_snapshot.transform_values(&:size)
      trace = trace_write_counts(result.runner_trace)
      {
        'trace_insert_statements' => trace,
        'candidate_rows_inside_tx' => counts,
        'note' => '源单登记 source_doc、仓行 shelf 由各源单授予；库存触发器写 inventory_movement 并归并 stock_summary，' \
                  '改写链写入 summary_rewrite，首次关联登记 summary_origin_binding，候选值记入 trigger_candidate_event。'
      }
    end
  end
end
