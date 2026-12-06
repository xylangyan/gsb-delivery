#!/usr/bin/env ruby
# frozen_string_literal: true

# End-to-end demonstration for ParseConfig::Editor (incremental, text-change
# driven parsing + diagnostics).
#
# Run from the repository root (or anywhere):
#   ruby utils/editor_demo.rb
#
# Every candidate is cross-checked against a complete native
# `ParseConfig.new` re-read of the same buffer (temporary file), including
# key order, group order, types and values.  The script exits non-zero if any
# check fails.

require_relative '../lib/parseconfig'

module Demo
  @checks = 0
  @failures = 0

  def self.check(label, condition, detail = nil)
    @checks += 1
    if condition
      puts "  [PASS] #{label}"
    else
      @failures += 1
      puts "  [FAIL] #{label}#{detail ? " -- #{detail}" : ''}"
    end
  end

  def self.section(title)
    puts
    puts '=' * 78
    puts title
    puts '=' * 78
  end

  def self.line_number(text, needle)
    text.each_line.with_index(1) do |line, index|
      return index if line.chomp == needle
    end
    raise "anchor line not found: #{needle.inspect}"
  end

  def self.native(text, separator: '=')
    ParseConfig::Editor.native_parse(text, separator: separator)
  end

  # Order-sensitive differential cross-check against the original reader.
  def self.cross_check(session, label)
    native = native(session.text, separator: session.separator)
    issues = ParseConfig::Editor.discrepancies(session.current, native)
    check("#{label}: 增量候选与原生完整重读一致 (键/组顺序, 类型, 值)", issues.empty?,
          issues.join(' | '))
    native
  end

  def self.print_report_brief(result)
    report = result.report
    puts "  版本 v#{result.version} 状态=#{result.status} 行数=#{result.lines.size}"
    puts "  本次变动段 (affected_scopes):"
    report.affected_scopes.each do |scope|
      puts "    - #{scope.label}  L#{scope.start_line}..L#{scope.end_line} " \
           "(#{scope.line_count} 行, #{scope.reread ? '重新解析' : '缓存复用'})"
    end
    puts "  实际重新读取的段 (reread_segments): " \
         "#{report.reread_segments.map { |s| s.label }.join(', ')}"
    puts "  复用未动的段 (reused_segments): " \
         "#{report.reused_segments.map { |s| s.label }.join(', ')}"
    ledger = report.read_ledger
    puts "  读取台账: 全文 #{ledger[:total_lines]} 行; 重解析 #{ledger[:lines_reread]} 行 / " \
         "#{ledger[:segments_reread]} 段; 复用 #{ledger[:lines_reused]} 行 / " \
         "#{ledger[:segments_reused]} 段"
  end

  def self.padded_repeat_doc
    padding = (1..40).map { |index| "# 设备大模板填充注释行 #{index}" }
    body = [
      'app_name = device-gateway',
      'region = cn-east-1',
      '',
      '[sys]',
      'sys_log = /var/log/device',
      'sys_level = info',
      '',
      '[net]',
      'iface = eth0',
      'mtu = 1500',
      '',
      '[svc]',
      'host = 10.0.0.1',
      'port = 8080',
      'mode = auto',
      '',
      '[svc]',
      'host = 10.0.0.2',
      'weight = 5',
      '',
      '[tail]',
      'token = old-token',
      'note = old-note'
    ]
    (padding + body).join("\n") + "\n"
  end

  def self.late_conflict_doc
    padding = (1..40).map { |index| "# 基线填充注释 #{index}" }
    body = [
      '# reserved ledger slot',
      'app = gateway',
      '',
      '[sys]',
      'level = info',
      '',
      '[net]',
      'iface = eth0',
      '',
      '[diag]',
      'enabled = on',
      '',
      '[ledger]',
      'retention = 90',
      'path = /var/lib/ledger'
    ]
    (padding + body).join("\n") + "\n"
  end

  def self.summary
    puts
    puts '=' * 78
    puts "演示完成: #{@checks} 项检查, #{@failures} 项失败"
    puts '=' * 78
    exit(@failures.zero? ? 0 : 1)
  end
end

puts 'ParseConfig::Editor 增量解析与诊断 — 端到端对拍演示'
puts "Ruby #{RUBY_VERSION}; ParseConfig incremental editor demo"

# ---------------------------------------------------------------------------
# 场景一: 前后多次重复同名组 [svc], 中间夹裸旗覆盖; 两次键修改分别对拍
# ---------------------------------------------------------------------------
Demo.section('场景一  重复同名组累积 / 裸旗覆盖留序 / 两处键修改原生对拍')

base = Demo.padded_repeat_doc
puts "基准模板共 #{base.lines.size} 行, 含 [sys] [net] [svc]x2 [tail] 四个作用域段。"

# --- 编辑 A: 改早期 [svc] 块中未被后续重复赋值的键 port -> 影响合并后的组 ---
session_a = ParseConfig::Editor.new(base)
Demo.check('A0 初始加载成功', session_a.current.ok?)
native_a0 = Demo.cross_check(session_a, 'A0 初始')
port_line = Demo.line_number(session_a.text, 'port = 8080')
first_svc_header = Demo.line_number(session_a.text, '[svc]')

result_a = session_a.replace_line(port_line, 'port = 8081')
puts "\n-- 编辑 A: 第 #{port_line} 行 `port = 8080` -> `port = 8081` (早期 svc 块独有键)"
Demo.print_report_brief(result_a)
changed_a = result_a.report.declared_changes.find { |d| d[:key] == 'port' }
puts "  影响键: 组作用域=#{changed_a[:scope]} 键=#{changed_a[:key]} " \
     "声明值=#{changed_a[:declared_value].inspect} 最终生效值=#{changed_a[:effective_value].inspect} " \
     "生效行=L#{changed_a[:effective_line]}"
puts "  仍遮住该变化的后来声明: #{changed_a[:shadowed_by].inspect.empty? ? '无' : changed_a[:shadowed_by].inspect}"
Demo.check('A1 候选解析成功', result_a.ok?, result_a.diagnostic&.message)
native_a = Demo.cross_check(session_a, 'A1 port 编辑')
Demo.check('A2 原生访问器 svc.port 一致',
           session_a['svc']['port'] == native_a['svc']['port'] &&
             session_a['svc']['port'] == '8081',
           "incremental=#{session_a['svc']['port'].inspect} native=#{native_a['svc']['port'].inspect}")
Demo.check('A3 svc 键顺序与原生一致',
           session_a['svc'].keys == native_a['svc'].keys &&
             session_a['svc'].keys == %w[host port mode weight],
           session_a['svc'].keys.inspect)
Demo.check('A4 只重解析第一个 [svc] 段',
           result_a.report.reread_segments.size == 1 &&
             result_a.report.reread_segments.first.scope == 'svc' &&
             result_a.report.reread_segments.first.header_line == first_svc_header,
           result_a.report.reread_segments.map(&:to_h).inspect)

# --- 编辑 B: 改早期 host, 但被第二个 [svc] 块的重复赋值抵消 ---
session_b = ParseConfig::Editor.new(base)
first_host_line = Demo.line_number(session_b.text, 'host = 10.0.0.1')
second_host_line = Demo.line_number(session_b.text, 'host = 10.0.0.2')

result_b = session_b.replace_line(first_host_line, 'host = 10.0.0.99')
puts "\n-- 编辑 B: 第 #{first_host_line} 行 `host = 10.0.0.1` -> `host = 10.0.0.99` " \
     "(被 L#{second_host_line} 第二个 [svc] 块的重复赋值抵消)"
Demo.print_report_brief(result_b)
changed_b = result_b.report.declared_changes.find { |d| d[:line] == first_host_line }
puts "  影响键: 组作用域=#{changed_b[:scope]} 键=#{changed_b[:key]} " \
     "声明值=#{changed_b[:declared_value].inspect} 最终生效值=#{changed_b[:effective_value].inspect}"
changed_b[:later_declarations].each do |later|
  puts "  后来声明仍遮住变化: L#{later[:line]} `#{later[:source]}` " \
       "=> #{later[:value].inspect} (#{later[:kind]})"
end
Demo.check('B1 候选解析成功', result_b.ok?, result_b.diagnostic&.message)
native_b = Demo.cross_check(session_b, 'B host 抵消编辑')
Demo.check('B2 最终 host 仍为后续重复值 10.0.0.2',
           session_b['svc']['host'] == '10.0.0.2' && native_b['svc']['host'] == '10.0.0.2',
           "incremental=#{session_b['svc']['host'].inspect}")
Demo.check('B3 报告识别到 1 条遮蔽链且无净有效变更',
           result_b.report.shadowed_changes.size == 1 &&
             result_b.report.effective_changes.empty?,
           "shadowed=#{result_b.report.shadowed_changes.size} " \
             "effective=#{result_b.report.effective_changes.size}")

# --- 编辑 C: 中间插入裸旗 svc 覆盖同名组 (留组顺序), 再追加第三个 [svc] 触发原生拒绝 ---
session_c = ParseConfig::Editor.new(base)
weight_line = Demo.line_number(session_c.text, 'weight = 5')
bare_line = weight_line + 1
puts "\n-- 编辑 C1: 在 L#{weight_line} `weight = 5` 后插入裸旗行 L#{bare_line} `svc`"
result_c1 = session_c.insert_line_after(weight_line, 'svc')
Demo.print_report_brief(result_c1)
Demo.check('C1 裸旗覆盖后候选成功', result_c1.ok?, result_c1.diagnostic&.message)
native_c1 = Demo.cross_check(session_c, 'C1 裸旗覆盖')
puts "  增量结果 session['svc']=#{session_c['svc'].inspect} (类型 #{session_c['svc'].class})"
puts "  原生结果 native['svc']=#{native_c1['svc'].inspect}; 组顺序 session.groups=#{session_c.groups.inspect}"
Demo.check('C2 裸旗把同名组当前值覆盖为 true', session_c['svc'] == true && native_c1['svc'] == true)
Demo.check('C3 组顺序保留 (svc 仍在首次组头位置)',
           session_c.groups == %w[sys net svc tail] &&
             session_c.groups.index('svc') == 2 &&
             native_c1.groups == %w[sys net svc tail])
puts "  累积成员仍可复查 source_map[:group_members]['svc']=#{session_c.result_at(1).source_map[:group_members]['svc'].keys.inspect}"

header_line = session_c.lines.size + 1
puts "\n-- 编辑 C2: 文件尾追加第三个同名组头 L#{header_line} `[svc]` 及其成员行"
session_c.append_line('[svc]')
session_c.append_line('host = 10.0.0.3')
result_c2 = session_c.current
Demo.print_report_brief(result_c2)
diagnostic_c = result_c2.diagnostic
puts "  诊断: code=#{diagnostic_c.code} 原生异常=#{diagnostic_c.native_error_class}"
puts "  实际出错行 L#{diagnostic_c.lineno}: #{diagnostic_c.source_line.inspect}"
puts "  原生消息: #{diagnostic_c.message}"
diagnostic_c.depends_on.each do |dep|
  puts "  所依赖的更早声明: L#{dep.lineno} `#{dep.source_line}` kind=#{dep.kind} " \
       "value=#{dep.value.inspect} type=#{dep.type}"
end
puts "  出错作用域段: #{result_c2.report.diagnostic_scope&.label} " \
     "L#{result_c2.report.diagnostic_scope&.start_line}..L#{result_c2.report.diagnostic_scope&.end_line}"
native_raised = nil
begin
  Demo.native(session_c.text)
rescue StandardError => error
  native_raised = error
end
Demo.check('C4 增量诊断定位到实际出错组头行',
           result_c2.error? && diagnostic_c.lineno == header_line &&
             diagnostic_c.source_line == '[svc]')
Demo.check('C5 诊断依赖指向中间裸旗声明行',
           diagnostic_c.depends_on.map(&:lineno) == [bare_line] &&
             diagnostic_c.depends_on.first.kind == :bare_flag)
Demo.check('C6 原生完整重读同样拒绝且消息一致',
           native_raised.is_a?(ArgumentError) && native_raised.message == diagnostic_c.message,
           native_raised.inspect)
Demo.check('C7 上一份成功解析 (v2 裸旗覆盖态) 仍可查看',
           session_c.last_good.version == 2 && session_c.last_good.ok? &&
             session_c.last_good['svc'] == true)
puts "  版本台账: #{session_c.versions.map { |v| "v#{v[:version]}:#{v[:status]}#{"@L#{v[:diagnostic_line]}" if v[:diagnostic_line]}" }.join('  ')}"
puts "  复查 v2 源位置: svc 裸旗行 = L#{session_c.result_at(2).source_map[:top_level]['svc'][:line]}"
puts "  复查 v4 诊断源行: #{session_c.result_at(4).diagnostic.source_location.inspect}"

# ---------------------------------------------------------------------------
# 场景二: 文件尾含分隔符 / 引号 / 注释的修改, 前半部原样时只重读相关段
# ---------------------------------------------------------------------------
Demo.section('场景二  文件尾分隔符+引号+注释修改: 验证只重新读取尾段')

session_d = ParseConfig::Editor.new(base)
total_lines = session_d.lines.size
tail_header = Demo.line_number(session_d.text, '[tail]')
tail_size = total_lines - tail_header + 1
note_line = Demo.line_number(session_d.text, 'note = old-note')
puts "模板共 #{total_lines} 行; 尾段 [tail] 位于 L#{tail_header}..L#{total_lines} (#{tail_size} 行)。"
puts "-- 修改 L#{note_line}: `note = old-note` -> `note = \"k=v\" # 尾注释`" \
     ' (同时含赋值分隔符 =、引号内分隔符 =、引号与 # 注释)'

result_d = session_d.replace_line(note_line, 'note = "k=v" # 尾注释')
Demo.print_report_brief(result_d)
Demo.check('D1 尾段修改候选成功', result_d.ok?, result_d.diagnostic&.message)
native_d = Demo.cross_check(session_d, 'D 尾段复合修改')
puts "  增量 tail.note = #{session_d['tail']['note'].inspect}"
puts "  原生 tail.note = #{native_d['tail']['note'].inspect} (ParseConfig 保留赋值行尾注释的实际语法)"
Demo.check('D2 值与原生逐字一致 (含引号/注释的实际处理)',
           session_d['tail']['note'] == native_d['tail']['note'] &&
             session_d['tail']['note'] == '"k=v" # 尾注释')
ledger_d = result_d.report.read_ledger
Demo.check('D3 只有 [tail] 一个段被重新解析',
           result_d.report.reread_segments.size == 1 &&
             result_d.report.reread_segments.first.scope == 'tail')
Demo.check('D4 重解析行数恰好等于尾段行数', ledger_d[:lines_reread] == tail_size,
           ledger_d.inspect)
Demo.check('D5 前半部全部段缓存复用 (行数未重读)',
           ledger_d[:lines_reused] == total_lines - tail_size &&
             result_d.report.reused_segments.map { |s| s.scope || '<top>' }.sort ==
               ['<top>', 'net', 'svc', 'svc', 'sys'].sort,
           result_d.report.reused_segments.map(&:label).inspect)

# ---------------------------------------------------------------------------
# 场景三: 早处编辑导致很晚类型冲突; 撤销恢复成功; 两版结果与源位置可复查
# ---------------------------------------------------------------------------
Demo.section('场景三  早处编辑 -> 很晚类型冲突 -> 撤销恢复; 版本与源位置复查')

conflict_doc = Demo.late_conflict_doc
session_e = ParseConfig::Editor.new(conflict_doc)
comment_line = Demo.line_number(session_e.text, '# reserved ledger slot')
ledger_header = Demo.line_number(session_e.text, '[ledger]')
retention_line = ledger_header + 1
puts "冲突模板共 #{session_e.lines.size} 行; 早期注释锚点 L#{comment_line}; " \
     "很晚的组头 [ledger] 在 L#{ledger_header}。"
Demo.check('E0 初始 v1 解析成功', session_e.result_at(1).ok?)
Demo.cross_check(session_e, 'E0 冲突模板初始')
puts "  v1 [ledger] 成员键顺序=#{session_e.result_at(1)['ledger'].keys.inspect}; " \
     "组头源位置 L#{session_e.result_at(1).source_map[:group_headers]['ledger'].first[:line]}"

puts "-- 早处编辑: L#{comment_line} 注释 `# reserved ledger slot` 改成裸旗 `ledger`"
result_e2 = session_e.replace_line(comment_line, 'ledger')
Demo.print_report_brief(result_e2)
diag_e2 = result_e2.diagnostic
puts "  诊断实际出错行 L#{diag_e2.lineno}: #{diag_e2.source_line.inspect} (距编辑点 #{diag_e2.lineno - comment_line} 行)"
puts "  依赖的更早声明: L#{diag_e2.depends_on.first.lineno} `#{diag_e2.depends_on.first.source_line}` " \
     "type=#{diag_e2.depends_on.first.type}"
Demo.check('E1 v2 报类型冲突且出错行是很晚的 [ledger]',
           result_e2.error? && diag_e2.code == :type_conflict &&
             diag_e2.lineno == ledger_header && diag_e2.source_line == '[ledger]')
Demo.check('E2 诊断依赖正是本次早处编辑行',
           diag_e2.depends_on.map(&:lineno) == [comment_line])
native_e_error = nil
begin
  Demo.native(session_e.text)
rescue StandardError => error
  native_e_error = error
end
Demo.check('E3 原生完整重读在同一行语义上拒绝 (同一异常消息)',
           native_e_error.is_a?(ArgumentError) && native_e_error.message == diag_e2.message)
Demo.check('E4 出错时上一份成功解析 v1 仍可查看',
           session_e.last_good.version == 1 && session_e.last_good.ok? &&
             session_e.last_good['ledger'].keys == %w[retention path])
versions_line = session_e.versions.map do |v|
  "v#{v[:version]}:#{v[:status]}#{v[:diagnostic_line] ? "@L#{v[:diagnostic_line]}" : ''} #{v[:text_digest]}"
end.join('  ')
puts "  版本台账: #{versions_line}"

puts "-- 撤销 (undo): 恢复 L#{comment_line} 的注释"
restored = session_e.undo
Demo.print_report_brief(restored)
Demo.check('E5 撤销后生成 v3 且解析恢复成功', restored.version == 3 && restored.ok?)
Demo.check('E6 撤销后缓冲区恢复为原注释行', restored.lines[comment_line - 1] == '# reserved ledger slot')
native_e3 = Demo.cross_check(session_e, 'E6 撤销恢复')
v1 = session_e.result_at(1)
v3 = session_e.result_at(3)
Demo.check('E7 v3 与 v1 的参数/组/键顺序/类型/值完全一致',
           v3.params == v1.params && v3.groups == v1.groups &&
             v3.params.keys == v1.params.keys &&
             v3['ledger'].keys == v1['ledger'].keys &&
             ParseConfig::Editor.discrepancies(v3, native_e3).empty?)
puts "  v1 源位置: ledger 组头 L#{v1.source_map[:group_headers]['ledger'].first[:line]}, " \
     "retention L#{v1.source_map[:group_members]['ledger']['retention'][:line]}"
puts "  v3 源位置: ledger 组头 L#{v3.source_map[:group_headers]['ledger'].first[:line]}, " \
     "retention L#{v3.source_map[:group_members]['ledger']['retention'][:line]}"
Demo.check('E8 两份成功解析的版本与源位置都可复查且行号一致',
           v1.version == 1 && v3.version == 3 &&
             v1.source_map[:group_headers]['ledger'].first[:line] == ledger_header &&
             v3.source_map[:group_headers]['ledger'].first[:line] == ledger_header &&
             v3.source_map[:group_members]['ledger']['retention'][:line] == retention_line)
puts "  v2 失败结果仍可复查诊断源行: #{session_e.result_at(2).diagnostic.to_h[:source].inspect}"

redone = session_e.redo
Demo.check("E9 redo 重新引入冲突 (v4 error @ L#{ledger_header})",
           redone.version == 4 && redone.error? && redone.diagnostic.lineno == ledger_header)
session_e.undo
Demo.check('E10 再次 undo 回到成功态 (v5)', session_e.current.version == 5 && session_e.current.ok?)

Demo.summary
