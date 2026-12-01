# frozen: utf-8
#
# Renders the regression result as machine-readable trace JSON and a human
# Markdown baseline comparison report.

require 'json'
require 'fileutils'

require_relative 'classifier'

module GsbRegression
  module Report
    def self.write_artifacts!(result, results_dir)
      FileUtils.mkdir_p(results_dir)
      json_path = File.join(results_dir, 'trace.json')
      md_path = File.join(results_dir, 'frozen-baseline.md')

      File.write(json_path, JSON.pretty_generate(result))
      File.write(md_path, render_markdown(result))

      { json: json_path, markdown: md_path }
    end

    def self.print_console(result, paths)
      summary = result[:summary]
      puts '=' * 78
      puts 'GSB1109-PERSONAL-43888 门店订单模型继承离线回归'
      puts "Geocoder #{result[:meta][:geocoder_version]} @ #{result[:meta][:geocoder_entry]}"
      puts "Ruby #{result[:meta][:ruby_version]}  git #{result[:meta][:git_commit]}"
      puts '=' * 78
      result[:scenarios].each do |scn|
        checks = result[:checks].select { |c| c[:scenario] == scn[:id] }
        passed = checks.count { |c| c[:status] == 'pass' }
        failed = checks.size - passed
        puts format('%-22s checks=%2d pass=%2d fail=%2d calls=%d',
                    scn[:id], checks.size, passed, failed, scn[:calls].size)
      end
      puts '-' * 78
      puts "TOTAL checks=#{summary[:total_checks]} pass=#{summary[:passed_checks]} fail=#{summary[:failed_checks]}"
      puts "checks_by_code=#{summary[:checks_by_code].inspect}"
      puts "frozen defect codes observed: #{summary[:defect_codes_observed_in_frozen].inspect}"
      puts "classifier probes: #{summary[:classifier_probes_passed]}/#{summary[:classifier_probes_total]} ok"
      puts '-' * 78
      result[:checks].each do |check|
        next if check[:status] == 'pass'
        puts "[FAIL #{check[:code]}] #{check[:id]} — #{check[:description]}"
        puts "    evidence: #{check[:evidence]}" if check[:evidence]
      end
      result[:classifier_probes].each do |probe|
        puts "[PROBE #{probe[:ok] ? 'OK' : 'BAD'}] #{probe[:probe]} expected=#{probe[:expected_code]} actual=#{probe[:actual_codes].inspect}"
      end
      puts '=' * 78
      puts "trace JSON : #{paths[:json]}"
      puts "baseline MD: #{paths[:markdown]}"
      puts '=' * 78
    end

    def self.render_markdown(result)
      md = []
      md << '# 门店订单 Geocoder 继承离线回归 —— 冻结版本实际对照（基线）'
      md << ''
      md << "任务：`#{result[:meta][:task]}`"
      md << ''
      md << '## 运行环境'
      md << ''
      md << '| 项 | 值 |'
      md << '| --- | --- |'
      md << "| 生成时间 (UTC) | #{result[:meta][:generated_at]} |"
      md << "| Ruby | #{result[:meta][:ruby_version]} (#{result[:meta][:ruby_platform]}) |"
      md << "| Geocoder | #{result[:meta][:geocoder_version]}（仓库快照 `lib/geocoder.rb`） |"
      md << "| Git 提交 | `#{result[:meta][:git_commit]}` |"
      md << "| 运行方式 | `BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby regression/run_regression.rb` |"
      md << "| 网络 | 无；`#{result[:meta][:network_access]}` |"
      md << ''

      summary = result[:summary]
      md << '## 总体结论'
      md << ''
      md << "- 检查项：#{summary[:total_checks]}，通过 #{summary[:passed_checks]}，失败 #{summary[:failed_checks]}。"
      md << "- 分类器自检（C1/C2/C3 三种失败可分清）：#{summary[:classifier_probes_passed]}/#{summary[:classifier_probes_total]} 通过。"
      md << "- 冻结版本真实场景中检出的缺陷码：`#{summary[:defect_codes_observed_in_frozen].join('`, `')}`（无则表示规范轨迹在冻结版本已全部通过）。"
      md << ''
      md << '| 失败码 | 含义 | 冻结版本是否检出 |'
      md << '| --- | --- | --- |'
      defect_table = [
        [Classifier::C1_CHILD_LOST_PARENT_FORWARD, '子类只声明反查后丢失父类正查声明：`geocode` 不发请求'],
        [Classifier::C2_SHARED_ROUTE_OVERWRITE, '两套声明仍在同一类，但共用一份 geocoder_options，后声明覆盖供应方/语言/参数路由'],
        [Classifier::C3_REVERSE_READS_PICKUP, '反查坐标绑定被正查列覆盖，读到刚写入的 pickup_lat/pickup_lon 而非 verify_lat/verify_lon']
      ]
      observed = summary[:defect_codes_observed_in_frozen]
      defect_table.each do |code, meaning|
        md << "| `#{code}` | #{meaning} | #{observed.include?(code) ? '**是（见下方场景）**' : '否'} |"
      end
      md << ''

      md << '## 场景轨迹与实际对照'
      md << ''
      result[:scenarios].each do |scn|
        md << "### #{scn[:id]} — #{scn[:title]}"
        md << ''
        md << "模型：`#{scn[:model]}`；实际发出定位请求 #{scn[:calls].size} 次。"
        md << ''
        md << '类级 `geocoder_options`（实际声明状态，块以 has_*_block 表示）：'
        md << ''
        md << '```ruby'
        md << JSON.pretty_generate(scn[:options])
        md << '```'
        md << ''
        md << '| 步骤 | 动作 | 预期供应方/查询 | 实际供应方/方向 | 实际查询 URL / 参数 | 替身标记(匹配) | 回调结果 | 步骤后写列快照 |'
        md << '| --- | --- | --- | --- | --- | --- | --- | --- |'
        scn[:steps].each do |step|
          expect = step[:expect_role]
          call = step[:calls]&.first
          expected_cell = expected_cell(step)
          if call
            actual_route = "`#{call[:provider]}` #{call[:direction]} (#{call[:lookup_name]})"
            url_cell = "`#{call[:url]}`"
            marker_cell = "#{call[:script_marker]} (#{call[:script_matched] ? 'matched' : 'UNMATCHED'})"
            events_cell = event_cell(step[:events])
          else
            actual_route = '**无请求**'
            url_cell = '—'
            marker_cell = '—'
            events_cell = event_cell(step[:events])
          end
          snapshot_cell = snapshot_cell(step[:snapshot_after])
          md << "| `#{step[:label]}` | `#{step[:action]}` | #{expected_cell} | #{actual_route} | #{url_cell} | #{marker_cell} | #{events_cell} | #{snapshot_cell} |"
        end
        md << ''
        md << "最终列快照：`#{JSON.generate(scn[:final])}`"
        md << ''

        scenario_checks = result[:checks].select { |c| c[:scenario] == scn[:id] }
        unless scenario_checks.empty?
          md << '判定：'
          md << ''
          md << '| 检查 | 结果 | 失败码 | 说明 / 证据 |'
          md << '| --- | --- | --- | --- |'
          scenario_checks.each do |check|
            status = check[:status] == 'pass' ? '✅ pass' : '❌ fail'
            evidence = check[:evidence].to_s.gsub('|', '\\|').gsub("\n", ' ')
            desc = check[:description].to_s.gsub('|', '\\|')
            md << "| `#{check[:id]}` | #{status} | `#{check[:code]}` | #{desc}#{evidence.empty? ? '' : "<br>证据：#{evidence}"} |"
          end
          md << ''
        end

        scenario_findings = result[:findings].select { |f| f[:scenario] == scn[:id] }
        scenario_findings.each do |finding|
          md << "> **根因 `#{finding[:code]}`**：#{finding[:title]}  \n> #{finding[:detail]}"
          md << ''
        end
      end

      independence_checks = result[:checks].select { |c| c[:scenario] == 'independence' }
      unless independence_checks.empty?
        md << '## 独立性与类级隔离判定（兄弟子类跑完后复查父类/审核子类）'
        md << ''
        md << checks_table(independence_checks)
        md << ''
      end

      twin_cross_checks = result[:checks].select { |c| c[:scenario] == 'twins' }
      twin_cross_findings = result[:findings].select { |f| f[:scenario] == 'twins' }
      if !twin_cross_checks.empty? || !twin_cross_findings.empty?
        md << '## 双向声明顺序对照（先正查 vs 先反查，两份应给相同轨迹）'
        md << ''
        md << checks_table(twin_cross_checks)
        md << ''
        twin_cross_findings.each do |finding|
          md << "> **根因 `#{finding[:code]}`**：#{finding[:title]}  \n> #{finding[:detail]}"
          md << ''
        end
      end

      md << '## 三类失败的区分能力（分类器自检）'
      md << ''
      md << '用三份手工构造的“坏轨迹”分别喂给同一个分类器，确认每种缺陷得到互不混淆的稳定代码：'
      md << ''
      md << '| 探针 | 期望代码 | 分类器实际给出的失败码 | 结果 |'
      md << '| --- | --- | --- | --- |'
      result[:classifier_probes].each do |probe|
        md << "| #{probe[:probe]} | `#{probe[:expected_code]}` | `#{probe[:actual_codes].join(', ')}` | #{probe[:ok] ? '✅ 正确区分' : '❌ 未区分'} |"
      end
      md << ''

      md << '## 冻结版本已通过项（实际对照保留）'
      md << ''
      passed = result[:checks].select { |c| c[:status] == 'pass' }
      if passed.empty?
        md << '_无_'
      else
        passed.group_by { |c| c[:scenario] }.each do |scenario_id, checks|
          md << "- **#{scenario_id}**"
          checks.each do |check|
            md << "  - `#{check[:id]}` — #{check[:description]}"
          end
        end
      end
      md << ''

      md << '## 复跑与升级门禁'
      md << ''
      md << '```bash'
      md << '# 离线复跑（使用仓库锁定的 .gsb bundle；不访问网络）'
      md << 'BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby regression/run_regression.rb'
      md << ''
      md << '# 经典 Test::Unit 回归（失败断言携带 C1/C2/C3 代码）'
      md << 'BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby regression/regression_test.rb'
      md << ''
      md << '# 升级后门禁：任一规范检查失败则以非零状态退出'
      md << 'BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby regression/run_regression.rb --strict'
      md << '```'
      md << ''
      md << '本报告由 `regression/lib/suite.rb` 针对当前工作区的 Geocoder 快照生成；'
      md << '完整逐次请求/回调/写列数据见同目录 `trace.json`。'
      md << ''

      md.join("\n")
    end

    def self.checks_table(checks)
      lines = ['| 检查 | 结果 | 失败码 | 说明 / 证据 |', '| --- | --- | --- | --- |']
      checks.each do |check|
        status = check[:status] == 'pass' ? '✅ pass' : '❌ fail'
        evidence = check[:evidence].to_s.gsub('|', '\\|').gsub("\n", ' ')
        desc = check[:description].to_s.gsub('|', '\\|')
        lines << "| `#{check[:id]}` | #{status} | `#{check[:code]}` | #{desc}#{evidence.empty? ? '' : "<br>证据：#{evidence}"} |"
      end
      lines.join("\n")
    end

    def self.expected_cell(step)
      role = step[:expect_role]
      case role
      when :forward_pickup
        'Nominatim 正查 zh/cn “松路 10 号” → N-CN (31,121)'
      when :forward_pickup_jp
        'Nominatim 正查 ja/jp “松路 10 号” → N-JP (35,139)'
      when :reverse_review
        'Photon 反查 en (30,120) → R-EN / 空保留'
      else
        role.to_s
      end
    end

    def self.event_cell(events)
      return '—' if events.nil? || events.empty?
      events.map do |event|
        parts = ["#{event[:direction]}", "n=#{event[:result_count]}"]
        parts << "marker=#{event[:marker]}" if event[:marker]
        parts << "name=#{event[:first_name].inspect}" if event[:first_name]
        parts << "addr=#{event[:first_address].inspect}" if event[:first_address]
        parts << "writes=#{JSON.generate(event[:writes])}" if event[:writes]
        parts.join('；')
      end.join('<br>')
    end

    def self.snapshot_cell(snapshot)
      return '—' unless snapshot
      JSON.generate(snapshot.reject { |_, value| value.nil? })
    end
  end
end
