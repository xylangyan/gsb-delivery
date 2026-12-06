# frozen_string_literal: true

require_relative 'review'
require_relative 'planner'

module GsbReview
  # 面向接班人的本机复核文本输出：固定票单、排除过程、补入清单、冲突与不可区分对。
  module TextReport
    module_function

    def plan_sheet(review)
      case_ = review.case_
      out = []
      out << "=== GSB 本机复核 · 补查前固定最低费用票单 ==="
      out << "案件: #{case_.name}（#{case_.dir}）"
      out << "原 CSV: #{case_.csv_path}（#{review.runs.first.row_count} 条数据行；重复货号按原件行号核对）"
      out << "核准配置（SmarterCSV 实际读取）: #{case_.configs.map(&:id).join('、')}"
      out << ''
      out << '-- 现存票联核查记录（按清单顺序）--'
      if case_.stubs.empty?
        out << '  （无现存票联记录）'
      end
      review.baseline.steps.each do |step|
        rec = step.record
        out << "  [#{rec.id}] #{rec.description}"
        out << "    相容配置: #{step.compatible_ids.empty? ? '无' : step.compatible_ids.join('、')}"
        out << "    排除配置: #{step.eliminated_ids.empty? ? '无' : step.eliminated_ids.join('、')}"
      end
      if review.baseline.conflict
        out << ''
        out << conflict_lines(review.baseline.conflict).join("\n")
        return out.join("\n")
      end
      out << "  => 票联排除后剩余配置: #{review.baseline.survivors.join('、')}"
      out << ''
      out << '-- 票联之后已共同确定的字段（可照原样补入新仓）--'
      print_field_entries(out, review.baseline_field_report)
      out << ''
      print_plan(out, review.plan)
      out << ''
      out << '说明: 票单在任何补查返回之前固定；所选探针的联合投影可分开所有“买得到证据”的可区分结果。'
      out.join("\n")
    end

    def handoff(review)
      out = []
      out << "=== GSB 本机复核 · 补查回执与新仓补入清单 ==="
      out << "案件: #{review.case_.name}"
      if review.baseline.conflict
        out << conflict_lines(review.baseline.conflict).join("\n")
        return out.join("\n")
      end
      out << "票联后剩余配置: #{review.baseline.survivors.join('、')}"
      out << ''
      print_plan(out, review.plan)
      out << ''
      if review.application
        out << '-- 离线补查替身回放回执 --'
        review.receipts.each do |receipt|
          out << "  票 #{receipt.ticket.id}（费用 #{receipt.ticket.price}，离线替身）:"
          receipt.records.each { |rec| out << "    - #{rec.description}" }
        end
        if review.application.conflict
          out << ''
          out << conflict_lines(review.application.conflict).join("\n")
          return out.join("\n")
        end
        out << ''
        out << "回执后剩余配置: #{review.application.survivors.join('、')}"
        out << ''
      end
      out << '-- 每个需补入字段的共同结论 --'
      print_field_entries(out, review.field_report)
      unresolved = review.field_report.reject(&:determined)
      if unresolved.any?
        out << ''
        out << "仍有 #{unresolved.size} 个字段在剩余配置下不一致，需要继续查单或人工裁定。"
        if review.plan&.indistinguishable_pairs&.any?
          out << '注意：其中包含买齐全部票仍无法分开的配置对（见上方“不可区分配置对”），' \
                 '现有票的固定粒度不允许把它们拼接成某一种类型。'
        end
      else
        out << ''
        out << '全部复核字段已在剩余配置下共同确定，可照清单补入新仓。'
      end
      out.join("\n")
    end

    def conflict_lines(conflict)
      lines = []
      lines << "!! 没有任何核准配置能相容全部已知核查记录"
      lines << "!! 最先无法相容的已知核查记录（第 #{conflict.index + 1} 条）:"
      lines << "   [#{conflict.record.id}] 来源=#{conflict.record.source} 票联=#{conflict.record.ticket || '-'}"
      lines << "   #{conflict.record.description}"
      lines << '   各候选配置在该记录粒度下的实际投影:'
      conflict.diagnostics.each do |d|
        lines << "     配置 #{d['config_id']}: #{d['projected'].inspect}  (事实 #{d['fact'].inspect})"
      end
      lines
    end

    def print_plan(out, plan)
      out << '-- 固定最低总费用票单（补查前给出）--'
      if plan.nil?
        out << '  （存在不相容记录，无法规划）'
        return
      end
      ids = plan.chosen_ids
      out << "  选定票号（升序）: [#{ids.join(', ')}]"
      out << "  最低总费用: #{plan.total_cost}"
      if plan.tickets.empty?
        if plan.indistinguishable_pairs.any?
          out << '  没有任何可购买的票能分开剩余分歧：最低费用为 0，且下列配置对买齐全部票仍不可区分。'
        else
          out << '  无需补查：票联证据已使所有补入字段共同确定。'
        end
      end
      plan.tickets.each do |ticket|
        out << "  票 #{ticket.id} · 费用 #{ticket.price} · #{ticket.title}"
        ticket.probes.each do |probe|
          out << "      探针 第#{probe.row}行 #{probe.field} · 粒度=#{probe.granularity}"
        end
      end
      if plan.indistinguishable_pairs.any?
        out << ''
        out << '  买齐全部票仍结果不同却看不出差异的配置对（不可区分，列出一对/全部）:'
        plan.indistinguishable_pairs.each do |pair|
          cells = pair.cells.map { |c| "第#{c.row}行#{c.field}" }.join('、')
          out << "    - 配置 #{pair.a} 与 #{pair.b}（分歧单元格: #{cells}；现有票的粒度无法分开）"
        end
      else
        out << '  不可区分配置对: 无（所有可区分补入结果都能由本票单分开）'
      end
    end

    def print_field_entries(out, entries)
      entries.each do |entry|
        if entry.determined
          desc = entry.new_warehouse_descriptor
          fact = entry.fact
          type_note =
            case fact.state
            when :string then "文本 #{fact.value.inspect} (#{fact.ruby_class})"
            when :numeric then "数值 #{fact.value.inspect} (#{fact.ruby_class})"
            when :nil then 'nil (NilClass，键存在)'
            when :absent then '键不出现 (absent)'
            else "#{fact.state} #{fact.value.inspect} (#{fact.ruby_class})"
            end
          out << "  第#{entry.row}行 #{entry.field}: #{type_note} => #{desc['instruction']}"
        else
          out << "  第#{entry.row}行 #{entry.field}: 剩余配置下仍不一致，需查单"
          entry.facts_by_config.each do |config_id, fact|
            out << "      配置 #{config_id}: #{fact.to_h.inspect}"
          end
        end
      end
    end
  end

  # 题面小样的端到端叙事与自检：库内断言 + 可由 CLI `demo` 直接回验。
  module Demo
    Check = Struct.new(:name, :ok, :detail)

    def self.check(name, ok, detail = nil)
      Check.new(name, ok, detail)
    end

    def self.run(io: $stdout, case_dir: nil)
      case_dir ||= File.expand_path('../../review/sample', __dir__)
      case_ = CaseLoader.load(case_dir)
      checks = []

      io.puts '### 1) 用 A/B/C 三个核准配置分别实际读取原 CSV（Ruby 解析路径）'
      runs = Runner.read_case(case_, path: :ruby)
      by_id = runs.each_with_object({}) { |r, acc| acc[r.config_id] = r }
      checks << check('三个配置都实际读出 3 行', runs.size == 3 && runs.all? { |r| r.row_count == 3 })

      matrix_expectations = {
        'A' => { [1, '金额'] => :absent, [2, '金额'] => :nil, [3, '金额'] => :numeric },
        'B' => { [1, '金额'] => :nil, [2, '金额'] => :nil, [3, '金额'] => :numeric },
        'C' => { [1, '金额'] => :absent, [2, '金额'] => :string, [3, '金额'] => :numeric }
      }
      matrix_expectations.each do |config_id, expected|
        run = by_id[config_id]
        expected.each do |(row, field), state|
          fact = run.fact_at(row, field)
          ok = fact.state == state
          checks << Check.new("配置 #{config_id} 第#{row}行 #{field} 事实=#{state}", ok, fact.to_h.inspect)
          io.puts "  配置 #{config_id}: 第#{row}行 #{field} => #{fact.to_h.inspect}#{'  OK' if ok}"
        end
        huo = run.fact_at(1, '货号')
        ok = huo.state == :string && huo.value == '001' && huo.ruby_class == 'String'
        checks << Check.new("配置 #{config_id} 货号仍为文本 001", ok, huo.to_h.inspect)
      end

      io.puts ''
      io.puts '### 2) 按旧纸票联（第一行空栏、第三行 1）排除配置'
      baseline = Evidence.filter(runs, case_.stubs)
      io.puts "  剩余配置: #{baseline.survivors.join(', ')}"
      checks << Check.new('票联后 A/B/C 全部相容', baseline.survivors == %w[A B C], baseline.survivors.inspect)

      io.puts ''
      io.puts '### 3) 补查前固定最低费用票单：应选票 30（费用 3）'
      plan = Planner.plan(case_, runs, baseline.survivors)
      io.puts "  选定: [#{plan.chosen_ids.join(', ')}] 总费用 #{plan.total_cost}"
      checks << Check.new('最低票单为 [30]', plan.chosen_ids == [30] && plan.total_cost == 3, plan.chosen_ids.inspect)

      io.puts ''
      io.puts '### 4) 撤去票 30 后：应选 10、20（费用 4）'
      catalog_without_30 = Case.new(
        name: case_.name, dir: case_.dir, csv_path: case_.csv_path, fields: case_.fields,
        configs: case_.configs, stubs: case_.stubs,
        tickets: case_.tickets.reject { |t| t.id.to_s == '30' },
        receipts: case_.receipts, description: case_.description
      )
      plan_without_30 = Planner.plan(catalog_without_30, runs, baseline.survivors)
      io.puts "  选定: [#{plan_without_30.chosen_ids.join(', ')}] 总费用 #{plan_without_30.total_cost}"
      checks << Check.new('撤去 30 后票单为 [10, 20]',
                         plan_without_30.chosen_ids == [10, 20] && plan_without_30.total_cost == 4,
                         plan_without_30.chosen_ids.inspect)

      io.puts ''
      io.puts '### 5) 离线补查替身实查票 30：第一行没有金额键、第二行金额为 nil'
      review = Review.new(case_, path: :ruby)
      review.apply_offline_double!
      receipt30 = review.receipts.find { |r| r.ticket.id.to_s == '30' }
      io.puts "  回执: #{receipt30.records.map(&:description).join(' | ')}"
      checks << Check.new('替身票 30 回执两条', receipt30.records.size == 2)
      checks << Check.new('回执第1行金额键不存在',
                         receipt30.records[0].observed['key_present'] == false)
      checks << Check.new('回执第2行金额为 nil',
                         receipt30.records[1].observed['state'] == 'nil')
      io.puts "  回执后选定配置: #{review.application.survivors.join(', ')}"
      checks << Check.new('实查 30 后选定 A', review.application.survivors == ['A'],
                         review.application.survivors.inspect)

      fields = review.field_report
      h1 = fields.find { |e| e.row == 1 && e.field == '货号' }
      a1 = fields.find { |e| e.row == 1 && e.field == '金额' }
      a2 = fields.find { |e| e.row == 2 && e.field == '金额' }
      a3 = fields.find { |e| e.row == 3 && e.field == '金额' }
      checks << Check.new('第1行货号补入为文本 "001"',
                         h1.determined && h1.fact.state == :string && h1.fact.value == '001', h1.to_h.inspect)
      checks << Check.new('第1行金额事实为键不出现', a1.determined && a1.fact.state == :absent, a1.to_h.inspect)
      checks << Check.new('第2行金额事实为 nil', a2.determined && a2.fact.state == :nil, a2.to_h.inspect)
      checks << Check.new('第3行金额事实为 Integer 1',
                         a3.determined && a3.fact.state == :numeric && a3.fact.value == 1 && a3.fact.ruby_class == 'Integer',
                         a3.to_h.inspect)

      io.puts ''
      io.puts '### 6) Ruby 解析路径与原生 C 解析路径回验同一小样'
      NativePath.ensure_available!
      native_runs = Runner.read_case(case_, path: :native)
      ruby_matrix = matrix_key(runs)
      native_matrix = matrix_key(native_runs)
      equal = ruby_matrix == native_matrix
      checks << Check.new('Ruby 路径与原生 C 路径事实矩阵一致', equal,
                         "native_loaded=#{NativePath.available?}")
      io.puts "  原生扩展已加载: #{NativePath.available?}; 两路径矩阵一致: #{equal}"

      io.puts ''
      failed = checks.reject(&:ok)
      if failed.empty?
        io.puts "DEMO OK: #{checks.size} 项回验全部通过（应选 30；撤去 30 选 10、20；实查 30 选定 A，货号仍为文本 001）。"
      else
        io.puts "DEMO FAILED: #{failed.size}/#{checks.size} 项未通过:"
        failed.each { |c| io.puts "  - #{c.name} (#{c.detail})" }
      end
      { ok: failed.empty?, checks: checks }
    end

    def self.matrix_key(runs)
      runs.map do |run|
        [run.config_id, run.facts.map { |(row, field), fact| [[row, field], fact.to_h] }]
      end
    end
  end
end
