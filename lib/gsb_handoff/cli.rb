# frozen_string_literal: true

require 'fileutils'
require 'json'
require 'optparse'

module GsbHandoff
  # Command-line entry point:
  #
  #   bin/gsb-handoff build   [--root DIR]   (re)generate the fixture package
  #   bin/gsb-handoff solve   [--root DIR]   compute the cheapest legal supplement
  #   bin/gsb-handoff replay  [--root DIR]   replay every shift with the solution
  #   bin/gsb-handoff diagnose [--root DIR] [--revoke P-A-EXP]
  #   bin/gsb-handoff verify  [--root DIR]   full acceptance + revocation diagnosis
  class Cli
    EXIT_OK = 0
    EXIT_FAILED = 1
    EXIT_USAGE = 2
    EXIT_BINDING = 3

    def self.run(argv)
      new.run(argv)
    end

    def initialize(default_root = FIXTURE_DIR)
      @default_root = default_root
    end

    def run(argv)
      args = argv.dup
      root = @default_root
      revoke = Scenario::REVOCATION_PERMIT

      parser = OptionParser.new do |opts|
        opts.banner = 'Usage: gsb-handoff COMMAND [--root DIR] [--revoke PERMIT]'
        opts.on('--root=DIR', 'fixture package root') { |v| root = File.expand_path(v) }
        opts.on('--revoke=ID', 'permit id to revoke for diagnosis') { |v| revoke = v }
        opts.on('-h', '--help') { puts opts; exit EXIT_USAGE }
      end

      begin
        parser.parse!(args)
      rescue OptionParser::InvalidOption => e
        warn e.message
        warn parser.help
        return EXIT_USAGE
      end

      command = args.shift

      case command
      when 'build' then cmd_build(root)
      when 'solve' then cmd_solve(root)
      when 'replay' then cmd_replay(root)
      when 'legacy' then cmd_legacy(root)
      when 'diagnose' then cmd_diagnose(root, revoke)
      when 'verify' then cmd_verify(root, revoke)
      when nil, 'help', '-h', '--help'
        puts parser.help
        EXIT_USAGE
      else
        warn "unknown command: #{command}"
        warn parser.help
        EXIT_USAGE
      end
    rescue BindingVerificationError => e
      warn "绑定核验失败（装载中止，未恢复任何补件字段）："
      e.problems.each { |p| warn "  - #{p.message}" }
      write_diagnostic_output(root, 'binding-error.json', { 'error' => e.message, 'problems' => e.problems.map(&:to_h) }) if root
      EXIT_BINDING
    rescue StandardError => e
      warn "错误: #{e.class}: #{e.message}"
      warn e.backtrace.first(8).map { |l| "  #{l}" }.join("\n") if ENV['GSB_DEBUG']
      EXIT_FAILED
    end

    private

    def cmd_build(root)
      summary = Builder.new(root).build
      puts "已生成夹具包：#{summary[:root]}"
      puts "  标准记录 #{summary[:records]} 条；许可 #{summary[:permits]} 条；班次 #{summary[:shifts]} 个"
      puts "  标准文件：#{summary[:cookies]}"
      EXIT_OK
    end

    def load_context(root)
      FileUtils.mkdir_p(File.join(root, 'out'))
      suite = ShiftSuite.from_file(File.join(root, 'shifts.json'))
      registry = PermissionRegistry.from_file(File.join(root, 'permissions.json'))
      bindings = JSON.parse(File.binread(File.join(root, 'bindings.json')))
      clock = Clock.new(suite.clock_anchor_unix)
      store = DocumentStore.new(base_dir: root, clock: clock)
      replay = Replay.new(clock: clock, document_store: store)
      primary = store.for(suite.shifts.first.artifact)
      optimizer = Optimizer.new(suite, registry, replay: replay, primary_document: primary)
      { suite: suite, registry: registry, bindings: bindings, clock: clock,
        store: store, replay: replay, primary: primary, optimizer: optimizer, root: root }
    end

    def write_json(path, data)
      File.write(path, JSON.pretty_generate(data) + "\n", encoding: 'utf-8')
    end

    def out_path(root, name)
      File.join(root, 'out', name)
    end

    def write_diagnostic_output(root, name, data)
      FileUtils.mkdir_p(File.join(root, 'out'))
      write_json(out_path(root, name), data)
    end

    def persist_solution(root, solution)
      write_json(out_path(root, 'supplement.chosen.json'), solution.supplement.to_h) if solution.supplement
      write_json(out_path(root, 'solution.json'), solution.to_h)
      if solution.supplement
        File.write(File.join(root, 'supplement.chosen.json'), solution.supplement.to_json, encoding: 'utf-8')
      end
    end

    # Replays every shift against the plain integer-second standard
    # file with no supplement: this is the view a legacy cookies.txt
    # consumer gets.  It is a demonstration of the rounding/order loss,
    # so the command always exits 0 while the report records failures.
    def cmd_legacy(root)
      ctx = load_context(root)
      reports = ctx[:replay].run_suite(ctx[:suite], {}, mode: :outbound)
      write_json(out_path(root, 'legacy-baseline-report.json'), {
        'note' => 'plain cookies.txt reconstruction, no supplement',
        'ok' => reports.all?(&:passed?),
        'reports' => reports.map(&:to_h),
      })
      puts '旧工具视角：仅标准 cookies.txt（整数秒、无创建时刻），不使用补件'
      print_reports(reports)
      EXIT_OK
    end

    def cmd_solve(root)
      ctx = load_context(root)
      solution = ctx[:optimizer].solve
      persist_solution(root, solution)
      print_solution(solution)
      solution.feasible? ? EXIT_OK : EXIT_FAILED
    end

    def print_solution(solution)
      if solution.feasible?
        puts "最优补件：费用 #{solution.cost}；登记次序键 #{solution.tie_key.inspect}"
        puts "  选用许可："
        solution.selected_permits.each { |p| puts "    seq=#{p.seq} #{p.id} (#{p.kind}, cost=#{p.cost})" }
        stats = solution.stats
        puts "  规模：注册许可 #{stats['registry_permit_count']}，活跃许可 #{stats['active_permit_count']}，" \
             "枚举子集 #{stats['subsets_enumerated']}，无关许可排除 #{stats['routine_permits_excluded']}"
      else
        puts '未找到合法补件：'
        puts "  未覆盖字段：#{solution.uncovered_slots.map { |no, f| "record##{no}##{f}" }.join(', ')}" if solution.uncovered_slots.any?
        puts "  原因：#{solution.reason}"
        puts "  统计：#{solution.stats.inspect}"
      end
    end

    def run_full_replay(ctx, solution)
      reports = ctx[:replay].run_suite(ctx[:suite], solution.supplement.override_map)
      write_json(out_path(ctx[:root], 'report.json'), {
        'ok' => reports.all?(&:passed?),
        'supplement' => 'out/supplement.chosen.json',
        'reports' => reports.map(&:to_h),
      })
      reports
    end

    def cmd_replay(root)
      ctx = load_context(root)
      solution = ctx[:optimizer].solve
      persist_solution(root, solution)
      return EXIT_FAILED unless solution.feasible?

      reports = run_full_replay(ctx, solution)
      print_reports(reports)
      reports.all?(&:passed?) ? EXIT_OK : EXIT_FAILED
    end

    def print_reports(reports)
      reports.each do |report|
        puts "#{report.passed? ? 'PASS' : 'FAIL'}  #{report.shift_id}  #{report.title}"
        report.step_reports.each do |step|
          mark = step.passed ? '  ok  ' : '  DIFF'
          puts "#{mark} t=#{step.at} #{step.url} -> #{ref_summary(step.actual_refs)}"
          if step.first_diff
            d = step.first_diff
            puts "       首个差异: #{d['kind']} record=##{d['record_no']} field=#{d['field']} :: #{d['reason']}"
          end
        end
      end
    end

    def ref_summary(refs)
      keys = refs.map { |r| r['ref'] }
      return keys.join(', ') if keys.size <= 12

      "#{keys.first(6).join(', ')}, ... (#{keys.size - 12} more) ..., #{keys.last(6).join(', ')}"
    end

    def cmd_diagnose(root, revoke)
      ctx = load_context(root)
      solution = ctx[:optimizer].solve
      unless solution.feasible?
        warn '完整许可集下也无解，无法做撤许可诊断'
        return EXIT_FAILED
      end
      persist_solution(root, solution)
      diagnosis = ctx[:optimizer].diagnose_revocation(solution, revoke)
      write_json(out_path(root, "diagnosis-#{revoke}.json"), diagnosis)
      print_diagnosis(diagnosis)
      EXIT_OK
    end

    def print_diagnosis(diagnosis)
      puts "撤去许可 #{diagnosis['revoked_permit']}（原最优解是否选用：#{diagnosis['revoked_permit_was_selected']}）"
      ff = diagnosis['first_failure']
      if ff.nil?
        puts '所有班次仍可核准。'
        return
      end
      d = ff['first_diff']
      puts "不能核准的班次：#{diagnosis['first_failure_shift_id']}"
      puts "时刻：#{ff['at']}；地址：#{ff['url']}"
      puts "首个差异：#{d['kind']}；原记录出现号：##{d['record_no']}；字段：#{d['field']}"
      puts "  期望原值：#{d['expected_value'].inspect}；文件取整值：#{d['actual_value'].inspect}" if d['expected_value'] || d['actual_value']
      puts "  绑定：#{d['binding'].inspect}"
      puts "  说明：#{d['reason']}"
    end

    def cmd_verify(root, revoke)
      checks = []
      check = ->(name, ok, detail = nil) { checks << { 'name' => name, 'passed' => !!ok, 'detail' => detail }; puts "#{ok ? 'PASS' : 'FAIL'}  #{name}#{detail ? " — #{detail}" : ''}" }

      ctx = load_context(root)
      bindings_by_fixture = ctx[:bindings]['records'].each_with_object({}) do |rec, h|
        h[rec['fixture_id']] = rec['record_no']
      end
      a_no = bindings_by_fixture.fetch(Scenario::A_ID)
      b_no = bindings_by_fixture.fetch(Scenario::B_ID)

      solution = ctx[:optimizer].solve
      persist_solution(root, solution)
      check.call('optimizer finds a feasible legal supplement', solution.feasible?, "cost=#{solution.cost} permits=#{solution.selected_permits.map(&:id).join('+')}")
      return finish_verify(root, checks, false) unless solution.feasible?

      chosen_path = out_path(root, 'supplement.chosen.json')
      reloaded_supplement = Supplement.from_json(File.binread(chosen_path))
      loaded = HandoffDocument.load(File.join(root, 'handoff', 'cookies.txt'), supplement: reloaded_supplement)
      restored_count = StoreSnapshot.all_cookies(loaded.jar).size
      check.call('supplement bindings verified before restore', restored_count == ctx[:bindings]['record_count'],
                 "restored #{restored_count}/#{ctx[:bindings]['record_count']} records")

      reports = run_full_replay(ctx, solution)
      reports_by_id = reports.each_with_object({}) { |r, h| h[r.shift_id] = r }
      check.call('all shifts pass with one chosen supplement', reports.all?(&:passed?),
                 reports.map { |r| "#{r.shift_id}=#{r.passed?}" }.join(' '))
      print_reports(reports)

      s1 = reports_by_id.fetch('S1-main-chain')
      step_child_102 = s1.step_reports.find { |s| s.at == '102.00' && s.url == Scenario::G1_CHILD_URL }
      step_parent_102 = s1.step_reports.find { |s| s.at == '102.00' && s.url == Scenario::G1_PARENT_URL }
      step_10325 = s1.step_reports.find { |s| s.at == '103.25' }
      step_1035 = s1.step_reports.find { |s| s.at == '103.50' }

      check.call('102s native A,B order (creation precedence over earlier B value)',
                 step_child_102.passed && step_child_102.actual_refs.map { |r| r['record_no'] } == [a_no, b_no],
                 "order=#{step_child_102.actual_refs.map { |r| r['ref'] }.join(',')}")
      check.call('102s parent address sends only parent-domain A',
                 step_parent_102.passed && step_parent_102.actual_refs.map { |r| r['record_no'] } == [a_no])
      check.call('103.25s A still present with true 103.5 expiry',
                 step_10325.passed && step_10325.actual_refs.map { |r| r['record_no'] }.include?(a_no) &&
                 step_10325.actual_refs.map { |r| r['record_no'] } == [a_no, b_no])
      check.call('103.5s A gone at exact expiry boundary',
                 step_1035.passed && step_1035.actual_refs.map { |r| r['record_no'] } == [b_no])

      s2 = reports_by_id.fetch('S2-correction-b')
      wo_step = s2.step_reports.find { |s| s.at == '102.75' }
      check.call('correction shift re-registers B in same scope via native replacement',
                 s2.passed? && wo_step.passed && wo_step.actual_refs.map { |r| r['ref'] } == ["rec:#{a_no}", 'wo:WO-B-REV2'],
                 "order=#{ref_summary(wo_step.actual_refs)}")
      s1_evidence_before = JSON.generate(s1.to_h)
      reversed_reports = ctx[:suite].shifts.reverse.map { |shift| ctx[:replay].run_shift(shift, solution.supplement.override_map) }
      s1_evidence_after = JSON.generate(reversed_reports.find { |r| r.shift_id == 'S1-main-chain' }.to_h)
      check.call('later/other shifts do not rewrite earlier shift evidence', s1_evidence_before == s1_evidence_after)

      stats = solution.stats
      check.call('optimization enumerates only the few conflict-group permits',
                 stats['active_permit_count'] <= 12 && stats['subsets_enumerated'] <= (1 << stats['active_permit_count']) &&
                 stats['routine_permits_excluded'] >= 3000,
                 "registered=#{stats['registry_permit_count']} active=#{stats['active_permit_count']} subsets=#{stats['subsets_enumerated']} excluded=#{stats['routine_permits_excluded']}")

      diagnosis = ctx[:optimizer].diagnose_revocation(solution, revoke)
      write_json(out_path(root, "diagnosis-#{revoke}.json"), diagnosis)
      ff = diagnosis['first_failure']
      d = ff&.dig('first_diff')
      canonical_diagnosis =
        diagnosis['first_failure_shift_id'] == 'S1-main-chain' &&
        ff['at'] == '103.25' &&
        d['kind'] == 'missing_member' &&
        d['record_no'] == a_no &&
        d['field'] == 'expires_at' &&
        d['expected_value'] == '103.5' &&
        d['actual_value'] == '103'
      check.call("revoking #{revoke} yields real shift/time/field/record diagnosis", canonical_diagnosis,
                 "shift=#{diagnosis['first_failure_shift_id']} at=#{ff&.dig('at')} record=##{d&.dig('record_no')} field=#{d&.dig('field')} #{d&.dig('expected_value')}~#{d&.dig('actual_value')}")
      print_diagnosis(diagnosis)

      summary = {
        'ok' => checks.all? { |c| c['passed'] },
        'root' => root,
        'solution' => solution.to_h,
        'checks' => checks,
        'diagnosis' => { revoke => diagnosis },
      }
      write_json(out_path(root, 'verify-summary.json'), summary)
      finish_verify(root, checks, summary['ok'])
    end

    def finish_verify(root, checks, ok)
      puts
      if ok
        puts 'VERIFY OK：全部验收项通过，一份补件覆盖所有班次，撤许可诊断符合题面。'
        EXIT_OK
      else
        failed = checks.reject { |c| c['passed'] }
        puts "VERIFY FAILED：#{failed.size} 项未通过"
        failed.each { |c| puts "  - #{c['name']} #{c['detail']}" }
        write_json(out_path(root, 'verify-summary.json'), { 'ok' => false, 'checks' => checks }) unless File.exist?(out_path(root, 'verify-summary.json'))
        EXIT_FAILED
      end
    end
  end
end
