#!/usr/bin/env ruby
# frozen_string_literal: true

# GSB1109-PERSONAL-43889
#
# 批准改动选优 + 两份站点根配置在各自环境下的真实 HOCON 解析复核。
#
# 设计原则（对应交接题面要求）：
#   * 所有“服务实际读出哪些来源”的结论都由仓库内原始 ruby-hocon 的
#     ConfigFactory.parse_file -> Config#resolve(ConfigResolveOptions.defaults)
#     产出（见 resolve_probe.rb，每个 站点×环境 一个全新进程），不修改库的
#     resolve 规则，不做静态猜测。
#   * 审批表中的每条操作被应用到真实文件（赋值用 ConfigDocument 保格式改写；
#     include/建文件用文件操作），随后整体复制到临时目录解析。
#   * 在满足“成本最小 + 依赖/同组约束 + 双根×全部环境来源断言”的组合中
#     枚举选最省；两个题面点名的伪解（删顶层赋值 / 只改共享列表）会被
#     真实解析证伪。
#
# 用法：
#   ruby gsb-handoff/optimizer.rb --selftest
#   ruby gsb-handoff/optimizer.rb --bundle-dir <题目录或材料目录> \
#        [--remove-source SRC] [--keep-source SRC] \
#        [--cloud-root cloud-root.conf] [--idc-root idc-root.conf] \
#        [--cloud-path cloud-collector.sources] \
#        [--idc-path idc-collector.sources] \
#        [--task3-path task-third.sources]
#   ruby gsb-handoff/optimizer.rb --inventory --bundle-dir <dir>

require 'json'
require 'pathname'
begin
  require 'csv'
  CSV_AVAILABLE = true
rescue LoadError
  CSV_AVAILABLE = false
end
require 'fileutils'
require 'tmpdir'
require 'optparse'
require 'open3'
require 'rbconfig'

WORKSPACE = File.expand_path('..', __dir__)
LOAD_PATH_LIB = File.join(WORKSPACE, 'lib')
$LOAD_PATH.unshift(LOAD_PATH_LIB)

PROBE = File.join(__dir__, 'resolve_probe.rb')
RUBY = RbConfig.ruby

# ---------------------------------------------------------------------------
# 真实解析：子进程调用 resolve_probe.rb，环境按场景注入（gem 的 ENV 快照
# 在探针进程启动时一次性建立，因此每场景独立进程是必须的）。
# ---------------------------------------------------------------------------
module RealResolve
  module_function

  def probe(root_file, paths, env)
    cmd = [RUBY, PROBE, root_file, JSON.generate(paths)]
    stdout, stderr, status = Open3.capture3(env, *cmd, chdir: WORKSPACE)
    parsed =
      begin
        JSON.parse(stdout)
      rescue JSON::ParserError
        { 'ok' => false, 'error' => "probe produced non-JSON: #{stdout[0, 500]} / stderr: #{stderr[0, 500]}" }
      end
    parsed['ok'] ? parsed['values'] : { '__resolve_error__' => parsed['error'] || stderr }
  end
end

# ---------------------------------------------------------------------------
# 审批操作模型
# ---------------------------------------------------------------------------
class Op
  attr_reader :id, :cost, :kind, :file, :path, :value, :include, :content,
              :requires_all, :co_group, :title

  def initialize(h)
    @id = h['id'] || h['op_id'] || h['operation_id']
    @cost = Float(h['cost'] || h['price'] || h['cost_points'] || 0)
    @kind = (h['kind'] || h['op'] || h['type'] || h['action'] || 'assign').to_s
    @file = h['file'] || h['target_file'] || h['path_file'] || h['artifact']
    @path = h['path'] || h['key'] || h['assignment_path']
    @value = h['value'] || h['new_value'] || h['replacement']
    @include = h['include'] || h['include_target'] || h['target']
    @content = h['content'] || h['file_content']
    @requires_all = Array(h['requires'] || h['requires_all'] || h['depends_on']).map(&:to_s)
    @co_group = Array(h['together'] || h['co_group'] || h['all_or_nothing']).map(&:to_s)
    @title = h['title'] || h['description'] || h['name'] || @id
  end

  def canonical_kind
    k = @kind.downcase
    return 'delete_assignment' if k.match?(/delete|remove_value|撤|删除|撤走/)
    return 'replace_with_include' if k.match?(/replace.*include|替换.*include|replace_with_include/)
    return 'add_include' if k.match?(/include.*add|add.*include|新增 include|添加 include|include/) && @include
    return 'remove_include' if k.match?(/remove.*include|删除 include/)
    return 'create_file' if k.match?(/create.*file|new.*file|建.*文件|新增片段|create_file/) || (@content && !@file)
    return 'set_value' if @path && !@value.nil?
    k
  end

  def to_h
    { id: @id, cost: @cost, kind: canonical_kind, file: @file, path: @path,
      value: @value, include: @include, requires: @requires_all,
      co_group: @co_group, title: @title }
  end
end

# ---------------------------------------------------------------------------
# 场景 / 需求模型
# ---------------------------------------------------------------------------
class Scenario
  attr_reader :name, :env

  def initialize(name, env)
    @name = name
    @env = env || {}
  end
end

class Site
  attr_reader :site, :root, :scenarios, :extract_paths

  def initialize(site, root, scenarios, extract_paths)
    @site = site
    @root = root
    @scenarios = scenarios
    @extract_paths = extract_paths
  end
end

class Requirements
  attr_accessor :remove_source, :keep_source, :idc_expected, :cloud_path,
                :idc_path, :task3_path

  def initialize(h = {})
    @remove_source = h['remove_source']
    @keep_source = h['keep_source'] || @remove_source
    @idc_expected = h['idc_expected'] # 可选：机房期望来源数组
    @cloud_path = h['cloud_path'] || 'cloud-collector.sources'
    @idc_path = h['idc_path'] || 'idc-collector.sources'
    @task3_path = h['task3_path'] || 'task-third.sources'
  end
end

# ---------------------------------------------------------------------------
# 材料包加载：优先识别本工具的规范 schema（selftest 即此格式），
# 对真实生成包做宽容的启发式映射，并可输出 inventory。
# ---------------------------------------------------------------------------
class Bundle
  attr_reader :dir, :ops, :sites, :requirements, :notes, :files

  def initialize(dir)
    @dir = File.expand_path(dir)
    @notes = []
    @files = discover_files
    @ops = load_ops
    @sites = load_sites
    @requirements = load_requirements
  end

  PRUNE_DIRS = %w[workspace attempt-1 attempts result verify review-engine-1
                  review review-engine evidence .git .gems node_modules .gsb
                  dispatch recording-state __pycache__].freeze

  def discover_files
    return [] unless Dir.exist?(@dir)
    results = []
    stack = [@dir]
    until stack.empty?
      dir = stack.pop
      Dir.entries(dir).sort.each do |entry|
        next if entry == '.' || entry == '..'
        full = File.join(dir, entry)
        if File.directory?(full)
          next if PRUNE_DIRS.include?(entry)
          stack << full
        elsif File.file?(full)
          results << full
        end
      end
    end
    results.sort
  end

  def rel(path)
    Pathname.new(path).relative_path_from(Pathname.new(@dir)).to_s rescue File.basename(path)
  end

  def read_json_any(name_pattern)
    @files.grep(name_pattern).each do |f|
      next unless f.match?(/\.json$/i)
      begin
        return [f, JSON.parse(File.read(f))]
      rescue JSON::ParserError
        next
      end
    end
    [nil, nil]
  end

  def load_ops
    ops_file, data = read_json_any(/approv|approval|operation|change|modification|op[-_]?table/i)
    ops = []
    if data.is_a?(Hash) && data['ops'].is_a?(Array)
      ops = data['ops'].map { |h| Op.new(h) }
    elsif data.is_a?(Array)
      ops = data.map { |h| Op.new(h) }
    end

    if ops.empty? && CSV_AVAILABLE
      # CSV 审批表兜底
      csv_file = @files.grep(/approv|approval|operation|change/i).find { |f| f.match?(/\.csv$/i) }
      if csv_file
        rows = CSV.read(csv_file, headers: true)
        ops = rows.map { |row| Op.new(row.to_h) }
        @notes << "审批表按 CSV 解析: #{rel(csv_file)} (#{ops.size} 条)"
      end
    elsif ops.empty? && !CSV_AVAILABLE
      @notes << '检测到可能的 CSV 审批表，但当前 Ruby 缺少 csv gem；请用 bundle exec 或安装 csv'
    end

    if ops.empty?
      # 任意 JSON 里看起来像操作记录的数组
      @files.grep(/\.json$/i).each do |f|
        data = JSON.parse(File.read(f)) rescue next
        candidate =
          if data.is_a?(Hash)
            data['operations'] || data['actions'] || data['items'] || data['records']
          elsif data.is_a?(Array)
            data
          end
        if candidate.is_a?(Array) && candidate.any? { |h| h.is_a?(Hash) && (h['cost'] || h['price'] || h['id'] || h['op_id']) }
          ops = candidate.map { |h| Op.new(h) }
          @notes << "操作记录启发式来自: #{rel(f)} (#{ops.size} 条)"
          break
        end
      end
    end

    @notes << "未找到任何审批操作" if ops.empty?
    ops
  end

  def load_env_matrix
    _f, data = read_json_any(/environment|env[-_]?values|env$/i)
    return {} unless data
    data
  end

  def load_sites
    env = load_env_matrix
    sites = []

    # 规范格式：{"sites":[{"site":"cloud","root":"cloud-root.conf",
    #   "scenarios":[{"name":"...","env":{...}}]}]}
    if env.is_a?(Hash) && env['sites'].is_a?(Array)
      env['sites'].each do |s|
        scenarios = Array(s['scenarios']).map { |sc| Scenario.new(sc['name'] || 'default', sc['env'] || {}) }
        scenarios = [Scenario.new('default-unset', {})] if scenarios.empty?
        paths = Array(s['extract_paths'] || [s['cloud_path'], s['idc_path'], s['task3_path']].compact)
        sites << Site.new(s['site'], s['root'], scenarios, paths)
      end
    else
      # 启发式：按根配置文件名推断站点；环境矩阵里每个允许值造一个场景
      conf_roots = @files.grep(/(^|\/)(cloud|yunqu|region).*\.conf$/i) +
                   @files.grep(/(^|\/)(idc|jifang|datacenter|dc).*\.conf$/i)
      conf_roots = @files.grep(/\.conf$/i) if conf_roots.empty?
      var_name = env.is_a?(Hash) && (env['optional_variable'] || env['variable'])
      allowed = env.is_a?(Hash) ? env['allowed_values'] || env['allowed'] : nil
      scenarios = [Scenario.new('default-unset', {})]
      if var_name && allowed.is_a?(Array)
        allowed.each_with_index do |v, i|
          val = v.is_a?(Hash) ? (v['value'] || v['env']) : v
          next if val.nil?
          scenarios << Scenario.new("allowed-#{i}-#{val}", { var_name => val.to_s })
        end
      end
      conf_roots.uniq.each do |root|
        base = File.basename(root, '.conf')
        site = base.match?(/cloud|yun/i) ? 'cloud' : base.match?(/idc|dc|data/i) ? 'idc' : base
        sites << Site.new(site, rel(root), scenarios, [])
      end
    end
    sites
  end

  def load_requirements
    _f, data = read_json_any(/requirement|criteria|acceptance/i)
    req = Requirements.new(data.is_a?(Hash) ? data : {})
    if data.nil? || !data['remove_source']
      # 命令行/默认值由 optimizer 覆盖；这里给不出真实来源名时保持 nil
    end
    req
  end
end

# ---------------------------------------------------------------------------
# 操作应用：把选中的操作落到临时材料树副本上
# ---------------------------------------------------------------------------
class Applier
  def initialize(bundle, work_dir)
    @bundle = bundle
    @work = work_dir
    # 只复制材料包中识别出的文件，保留相对目录结构（避免把题目录下的
    # workspace/attempt 等控制树整棵拷入临时目录）。
    bundle.files.each do |source|
      relative = bundle.rel(source)
      destination = File.join(@work, relative)
      FileUtils.mkdir_p(File.dirname(destination))
      FileUtils.cp(source, destination)
    end
  end

  def target_path(file)
    return nil unless file
    candidate = File.join(@work, file)
    File.expand_path(candidate)
  end

  def apply(op)
    case op.canonical_kind
    when 'create_file'
      path = target_path(op.file) || File.join(@work, op.include || "fragment-#{op.id}.conf")
      FileUtils.mkdir_p(File.dirname(path))
      File.write(path, op.content || "# 由审批操作 #{op.id} 创建\n")
      return { op: op.id, applied: 'create_file', file: File.join(@bundle.dir, op.file || op.include) }
    when 'add_include'
      path = target_path(op.file)
      raise "include 操作缺少目标根文件: #{op.file}" unless path && File.file?(path)
      text = File.read(path)
      line = "include \"#{op.include}\"\n"
      unless text.include?(line.strip)
        # 插在文件头部注释块之后（简单稳妥：直接置于首行）
        File.write(path, line + text)
      end
      return { op: op.id, applied: 'add_include', file: op.file, include: op.include }
    when 'replace_with_include'
      # 把目标赋值行原地替换为 include 行：位置保持在原赋值处（通常在共享
      # include 之后），从而让被包含片段的覆盖层按 HOCON 合并顺序生效。
      path = target_path(op.file)
      raise "替换为 include 操作缺少目标根文件: #{op.file}" unless path && File.file?(path)
      lines = File.readlines(path)
      assignment_re = /^\s*#{Regexp.escape(op.path)}\s*=/
      replaced = false
      lines.map! do |line|
        if !replaced && line =~ assignment_re
          replaced = true
          "include \"#{op.include}\"\n"
        else
          line
        end
      end
      unless replaced
        lines << "include \"#{op.include}\"\n"
      end
      File.write(path, lines.join)
      return { op: op.id, applied: 'replace_with_include', file: op.file,
               path: op.path, include: op.include, in_place: replaced }
    when 'remove_include'
      path = target_path(op.file)
      text = File.read(path)
      text = text.lines.reject { |l| l =~ /include\s+["']#{Regexp.escape(op.include)}["']/ }.join
      File.write(path, text)
      return { op: op.id, applied: 'remove_include', file: op.file, include: op.include }
    when 'delete_assignment', 'set_value'
      path = target_path(op.file)
      raise "赋值操作缺少目标文件: #{op.file}" unless path && File.file?(path)
      require 'hocon/parser/config_document_factory'
      doc = Hocon::Parser::ConfigDocumentFactory.parse_string(File.read(path))
      doc = if op.canonical_kind == 'delete_assignment'
              doc.remove_value(op.path)
            else
              doc.set_value(op.path, op.value.to_s)
            end
      File.write(path, doc.render)
      return { op: op.id, applied: op.canonical_kind, file: op.file, path: op.path }
    else
      raise "未知操作类型: #{op.kind} (#{op.id})"
    end
  end
end

# ---------------------------------------------------------------------------
# 组合约束
# ---------------------------------------------------------------------------
class Constraints
  def initialize(ops)
    @by_id = ops.each_with_object({}) { |op, h| h[op.id] = op }
  end

  # 返回 nil 表示合法；否则返回原因
  def violation(selected_ids)
    sel = selected_ids.to_set
    selected_ids.each do |id|
      op = @by_id[id]
      return "#{id} 不存在于审批表" unless op
      op.requires_all.each do |req|
        return "#{id} 依赖 #{req}，但组合未包含" unless sel.include?(req)
      end
      group = op.co_group
      if group.any?
        members = (group + [id]).uniq
        chosen = members.count { |m| sel.include?(m) }
        return "#{id} 属于必须一起使用的组 #{members.join('+')}，当前只选了 #{chosen}/#{members.size}" if chosen.positive? && chosen < members.size
      end
    end
    nil
  end
end

# ---------------------------------------------------------------------------
# 评估一个组合：应用操作 -> 双根×全环境真实解析 -> 来源集合
# ---------------------------------------------------------------------------
class Evaluation
  attr_reader :resolutions, :apply_log, :resolve_errors

  def initialize(bundle, combo_ops, requirements)
    @bundle = bundle
    @req = requirements
    @apply_log = []
    @resolve_errors = []
    @resolutions = {} # site -> scenario -> {path => values}
    evaluate(combo_ops)
  end

  def ok?
    @resolve_errors.empty? && requirement_failures.empty?
  end

  def requirement_failures
    @failures ||= check_requirements
  end

  private

  def evaluate(combo_ops)
    Dir.mktmpdir('gsb-hocon-run-') do |work|
      applier = Applier.new(@bundle, work)
      combo_ops.each { |op| @apply_log << applier.apply(op) }

      @bundle.sites.each do |site|
        root_abs = File.join(work, site.root)
        @resolutions[site.site] = {}
        site.scenarios.each do |scenario|
          paths = site.extract_paths.empty? ? [@req.cloud_path, @req.idc_path, @req.task3_path].uniq : site.extract_paths
          values = RealResolve.probe(root_abs, paths, scenario.env)
          if values.key?('__resolve_error__')
            @resolve_errors << { site: site.site, scenario: scenario.name, root: site.root,
                                 error: values['__resolve_error__'] }
          end
          @resolutions[site.site][scenario.name] = { 'env' => scenario.env, 'values' => values }
        end
      end
    end
  end

  def source_list(site, scenario_name, path)
    node = @resolutions.dig(site, scenario_name)
    return nil unless node.is_a?(Hash) && node['values'].is_a?(Hash)
    v = node['values'][path]
    v.is_a?(Array) ? v.map(&:to_s) : nil
  end

  def check_requirements
    failures = []
    cloud_scenarios = @resolutions['cloud']&.keys || []
    cloud_scenarios.each do |sc|
      list = source_list('cloud', sc, @req.cloud_path)
      if list.nil?
        failures << "云区[#{sc}] 未取到 #{@req.cloud_path} 的来源列表"
      elsif @req.remove_source && list.include?(@req.remove_source)
        failures << "云区[#{sc}] #{@req.cloud_path} 仍含待移除源 #{@req.remove_source}: #{list.inspect}"
      end
    end

    task_scenarios = @resolutions['task-third'] || @resolutions.values.find { |h| h }
    # task-third 通常挂在共享片段里，跟随任意根解析；优先在 cloud 根的结果里取 task3 路径
    [['cloud', cloud_scenarios.first], ['idc', (@resolutions['idc']&.keys || []).first]].each do |site, sc|
      next unless sc
      list = source_list(site, sc, @req.task3_path)
      next if list.nil?
      if @req.keep_source && !list.include?(@req.keep_source)
        failures << "第三任务[#{site}/#{sc}] #{@req.task3_path} 丢失必需源 #{@req.keep_source}: #{list.inspect}"
      end
    end

    if @req.idc_expected
      idc_sc = (@resolutions['idc']&.keys || []).first
      list = idc_sc && source_list('idc', idc_sc, @req.idc_path)
      if list && list != @req.idc_expected
        failures << "机房[#{idc_sc}] #{@req.idc_path} 与审过范围不一致: 实际 #{list.inspect} 期望 #{@req.idc_expected.inspect}"
      end
    end
    failures
  end
end

# ---------------------------------------------------------------------------
# 枚举选优
# ---------------------------------------------------------------------------
class Optimizer
  def initialize(bundle, requirements)
    @bundle = bundle
    @req = requirements
    @constraints = Constraints.new(bundle.ops)
  end

  def run
    results = []
    ops = @bundle.ops
    n = ops.size
    (0..n).each do |size|
      ops.combination(size).each do |combo|
        ids = combo.map(&:id)
        violation = @constraints.violation(ids)
        next if violation
        ev = Evaluation.new(@bundle, combo, @req)
        feasible = ev.ok?
        cost = combo.sum(&:cost)
        results << {
          ids: ids, ops: combo.map(&:to_h), cost: cost, size: size,
          feasible: feasible,
          failures: ev.requirement_failures,
          resolve_errors: ev.resolve_errors,
          resolutions: ev.resolutions,
          apply_log: ev.apply_log
        }
      end
    end

    feasible = results.select { |r| r[:feasible] }
    best = feasible.min_by { |r| [r[:cost], r[:size], r[:ids].join('+')] }
    { all: results, feasible: feasible, best: best }
  end
end

# ---------------------------------------------------------------------------
# 报告渲染
# ---------------------------------------------------------------------------
module Report
  module_function

  def source_table(resolutions, req)
    lines = []
    resolutions.each do |site, scenarios|
      scenarios.each do |scenario_name, node|
        env_desc = node['env'].empty? ? '变量缺省(unset)' : node['env'].map { |k, v| "#{k}=#{v.inspect}" }.join(', ')
        lines << "- 站点 `#{site}` / 环境 `#{scenario_name}`（#{env_desc}）"
        node['values'].each do |path, value|
          next if path.end_with?('#present')
          lines << "  - `#{path}` => #{value.inspect}"
        end
      end
    end
    lines.join("\n")
  end

  def render_selftest(result, bundle)
    best = result[:best]
    out = +"# GSB1109-PERSONAL-43889 自检报告（真实 ruby-hocon 解析）\n\n"
    out << "本报告由 `gsb-handoff/optimizer.rb --selftest` 生成，材料为 `gsb-handoff/selftest/bundle/` " \
           "中复刻题面拓扑的最小实例（名称为示意，机制与题面一致）。\n\n"
    out << "## 材料包发现\n\n"
    out << "- 操作数: #{bundle.ops.size}\n"
    out << "- 站点: #{bundle.sites.map { |s| "#{s.site}(#{s.root}, #{s.scenarios.size} 场景)" }.join('; ')}\n"
    out << "- 备注: #{bundle.notes.join('；')}\n\n"

    out << "## 基线（不选任何改动）实际解析\n\n"
    base = Evaluation.new(bundle, [], bundle.requirements)
    out << source_table(base.resolutions, bundle.requirements) << "\n\n"
    out << "基线断言失败: #{base.requirement_failures.empty? ? '无（目标源在云区存在，符合“待移除”起点）' : base.requirement_failures.map { |f| "- #{f}" }.join("\n")}\n\n"

    trap_ids = ['OP-DEL-CLOUD-TOP', 'OP-EDIT-SHARED-LIST']
    trap_ids.each do |tid|
      op = bundle.ops.find { |o| o.id == tid }
      next unless op
      ev = Evaluation.new(bundle, [op], bundle.requirements)
      out << "## 伪解复核: #{tid}（#{op.title}，成本 #{op.cost}）\n\n"
      out << "- 约束: #{Constraints.new(bundle.ops).violation([tid]) || '满足'}\n"
      out << "- 解析错误: #{ev.resolve_errors.empty? ? '无' : ev.resolve_errors.inspect}\n"
      out << "- 需求断言:\n"
      out << (ev.requirement_failures.empty? ? "  - 全部满足（不应出现）\n" : ev.requirement_failures.map { |f| "  - ✗ #{f}" }.join("\n") << "\n")
      out << "\n实际来源:\n\n" << source_table(ev.resolutions, bundle.requirements) << "\n\n"
    end

    out << "## 枚举结果\n\n"
    out << "- 合法组合总数（满足依赖约束）: #{result[:all].size}\n"
    out << "- 同时满足全部解析断言的组合数: #{result[:feasible].size}\n\n"
    if best
      out << "## 最省组合\n\n"
      out << "- 操作: #{best[:ids].join(' + ')}\n"
      out << "- 总成本: #{best[:cost]}\n"
      out << "- 应用日志: #{best[:apply_log].map { |a| "#{a[:op]}:#{a[:applied]}" }.join('; ')}\n\n"
      out << "### 最省组合下两个采集器与第三任务的实际来源\n\n"
      out << source_table(best[:resolutions], bundle.requirements) << "\n"
    else
      out << "## 无可行组合\n\n没有任何已批准组合能同时满足双根×全环境断言。\n"
    end
    out
  end
end

# ---------------------------------------------------------------------------
# 自检夹具：复刻题面描述的拓扑与审批表
# ---------------------------------------------------------------------------
SELFTEST_DIR = File.join(__dir__, 'selftest', 'bundle')

def write_selftest_fixture
  FileUtils.mkdir_p(File.join(SELFTEST_DIR, 'fragments'))

  File.write(File.join(SELFTEST_DIR, 'environment.json'), JSON.pretty_generate({
    question_id: 'SELFTEST-GSB1109-43889',
    note: '复刻题面：可选源变量缺省(unset)时落回共享片段原列表；允许值含一个环境列表场景',
    optional_variable: 'CLOUD_COLLECTOR_SOURCE_OVERRIDE',
    allowed_values: [
      { value: nil, label: 'unset-default' },
      { env: { 'CLOUD_COLLECTOR_SOURCE_OVERRIDE.0' => 'src-env-a',
               'CLOUD_COLLECTOR_SOURCE_OVERRIDE.1' => 'src-env-b' }, label: 'env-list' }
    ],
    sites: [
      { site: 'cloud', root: 'cloud-root.conf', scenarios: [
        { name: 'cloud-default-unset', env: {} },
        { name: 'cloud-env-list', env: { 'CLOUD_COLLECTOR_SOURCE_OVERRIDE.0' => 'src-env-a',
                                         'CLOUD_COLLECTOR_SOURCE_OVERRIDE.1' => 'src-env-b' } }
      ] },
      { site: 'idc', root: 'idc-root.conf', scenarios: [
        { name: 'idc-default-unset', env: {} }
      ] }
    ]
  }))

  File.write(File.join(SELFTEST_DIR, 'fragments', 'shared.conf'), <<~HOCON)
    // 共享 HOCON 片段：云区根与机房根共同 include
    // 共享片段里原先的源列表；src-gamma 是要从云区移除、但第三个采集任务仍需要的源
    sources.original = ["src-alpha", "src-beta", "src-gamma", "src-delta"]

    // 云区采集器在共享片段中的缺省来源 = 共享原列表；
    // 可选源变量 CLOUD_COLLECTOR_SOURCE_OVERRIDE 未设时，下面的可选赋值不生效，
    // 落回上一层（即 sources.original 的原列表）。
    cloud-collector.sources = ${sources.original}
    cloud-collector.sources = ${?CLOUD_COLLECTOR_SOURCE_OVERRIDE}

    // 机房采集器同一行：只继承共享部分，不拼本地列表
    idc-collector.sources = ${sources.original}

    // 共用的第三个采集任务：原来源必须保留 src-gamma
    task-third.sources = ${sources.original}
  HOCON

  File.write(File.join(SELFTEST_DIR, 'cloud-root.conf'), <<~HOCON)
    // 云区站点根配置
    include "fragments/shared.conf"

    // 云区顶层赋值：引用原值（自引用拼接捕获 include 层的共享列表）再拼云区本地列表
    cloud-collector.sources = ${cloud-collector.sources} [ "src-cloud-local" ]
  HOCON

  File.write(File.join(SELFTEST_DIR, 'idc-root.conf'), <<~HOCON)
    // 机房站点根配置
    include "fragments/shared.conf"

    // 机房根的同一行只继承共享部分（无本地拼接、无顶层覆盖）
    idc-collector.sources = ${sources.original}
  HOCON

  File.write(File.join(SELFTEST_DIR, 'approvals.json'), JSON.pretty_generate({
    question_id: 'SELFTEST-GSB1109-43889',
    note: '示意审批表：操作针对真实赋值/include；含成本与必须一起使用的组合',
    ops: [
      { id: 'OP-DEL-CLOUD-TOP', cost: 1, kind: 'delete_assignment',
        file: 'cloud-root.conf', path: 'cloud-collector.sources',
        title: '撤走云区顶层拼接赋值（题面伪解一：变量缺省时旧源经共享 include 回来）' },
      { id: 'OP-EDIT-SHARED-LIST', cost: 2, kind: 'set_value',
        file: 'fragments/shared.conf', path: 'sources.original',
        value: '["src-alpha", "src-beta", "src-delta"]',
        title: '只改共享列表删掉 src-gamma（题面伪解二：第三任务与机房原来源同时消失）' },
      { id: 'OP-SET-CLOUD-FILTERED', cost: 6, kind: 'set_value',
        file: 'cloud-root.conf', path: 'cloud-collector.sources',
        value: '["src-alpha", "src-beta", "src-delta", "src-cloud-local"]',
        title: '直接把云区顶层赋值换成不含 gamma 的显式列表（单操作可行但贵）' },
      { id: 'OP-CREATE-CLOUD-FRAGMENT', cost: 1, kind: 'create_file',
        file: 'fragments/cloud-filtered.conf',
        content: "// 云区专用覆盖片段：在共享原列表基础上仅移除 src-gamma，保留云区本地源\ncloud-collector.sources = [\"src-alpha\", \"src-beta\", \"src-delta\", \"src-cloud-local\"]\n",
        title: '新建云区专用覆盖片段（仅移除 gamma、保留本地源的最终云区列表）' },
      { id: 'OP-REPLACE-TOP-WITH-INCLUDE', cost: 2, kind: 'replace_with_include',
        file: 'cloud-root.conf', path: 'cloud-collector.sources', include: 'fragments/cloud-filtered.conf',
        requires: ['OP-CREATE-CLOUD-FRAGMENT'],
        co_group: ['OP-CREATE-CLOUD-FRAGMENT', 'OP-REPLACE-TOP-WITH-INCLUDE'],
        title: '把云区顶层拼接行原地替换为 include 专用片段（必须与建片段一起使用）' },
      { id: 'OP-DELETE-CLOUD-CONCAT-LINE', cost: 1, kind: 'delete_assignment',
        file: 'cloud-root.conf', path: 'cloud-collector.sources',
        title: '删除云区旧拼接行（与 include 组合配合，使专用片段成为最终值）' },
      { id: 'OP-ADD-ORPHAN-INCLUDE', cost: 1, kind: 'add_include',
        file: 'cloud-root.conf', include: 'fragments/does-not-exist.conf',
        title: '孤儿 include（引用不存在片段；且未与建文件操作配对，应被约束/解析否决）' }
    ]
  }))

  File.write(File.join(SELFTEST_DIR, 'requirements.json'), JSON.pretty_generate({
    remove_source: 'src-gamma',
    keep_source: 'src-gamma',
    cloud_path: 'cloud-collector.sources',
    idc_path: 'idc-collector.sources',
    task3_path: 'task-third.sources',
    idc_expected: ['src-alpha', 'src-beta', 'src-gamma', 'src-delta']
  }))
end

def run_selftest
  write_selftest_fixture
  bundle = Bundle.new(SELFTEST_DIR)
  req = bundle.requirements
  req.remove_source ||= 'src-gamma'
  req.keep_source ||= 'src-gamma'
  optimizer = Optimizer.new(bundle, req)
  result = optimizer.run

  report = Report.render_selftest(result, bundle)
  report_path = File.join(__dir__, 'selftest-report.md')
  File.write(report_path, report)
  File.write(File.join(__dir__, 'selftest-result.json'), JSON.pretty_generate(
    best: result[:best] ? result[:best].slice(:ids, :cost, :size, :feasible) : nil,
    feasible_count: result[:feasible].size,
    combo_count: result[:all].size,
    feasible_combos: result[:feasible].map { |r| { ids: r[:ids], cost: r[:cost] } }
  ))

  puts report
  puts "\n[selftest] 报告已写入: #{report_path}"
  puts "[selftest] 最优组合: #{result[:best]&.dig(:ids)&.join(' + ')} 成本=#{result[:best]&.dig(:cost)}"
  result[:best] ? 0 : 1
end

def run_bundle(dir, opts)
  bundle = Bundle.new(dir)
  req = bundle.requirements
  req.remove_source = opts[:remove_source] || req.remove_source
  req.keep_source = opts[:keep_source] || req.keep_source || req.remove_source
  req.cloud_path = opts[:cloud_path] || req.cloud_path
  req.idc_path = opts[:idc_path] || req.idc_path
  req.task3_path = opts[:task3_path] || req.task3_path
  if opts[:cloud_root] || opts[:idc_root]
    bundle.sites.each do |site|
      site.instance_variable_set(:@root, opts[:cloud_root]) if site.site == 'cloud' && opts[:cloud_root]
      site.instance_variable_set(:@root, opts[:idc_root]) if site.site == 'idc' && opts[:idc_root]
    end
  end

  if opts[:inventory]
    inv = {
      dir: bundle.dir,
      files: bundle.files.map { |f| bundle.rel(f) },
      notes: bundle.notes,
      ops: bundle.ops.map(&:to_h),
      sites: bundle.sites.map { |s| { site: s.site, root: s.root, scenarios: s.scenarios.map(&:name), paths: s.extract_paths } },
      requirements: { remove_source: req.remove_source, keep_source: req.keep_source,
                     cloud_path: req.cloud_path, idc_path: req.idc_path, task3_path: req.task3_path }
    }
    puts JSON.pretty_generate(inv)
    return 0
  end

  optimizer = Optimizer.new(bundle, req)
  result = optimizer.run
  File.write(File.join(__dir__, 'bundle-result.json'), JSON.pretty_generate(
    best: result[:best] ? result[:best].slice(:ids, :cost, :size, :feasible) : nil,
    feasible_combos: result[:feasible].map { |r| { ids: r[:ids], cost: r[:cost], failures: r[:failures] } },
    all_combo_count: result[:all].size
  ))

  md = +"# 真实材料包选优结果（#{dir}）\n\n"
  md << "- 操作数: #{bundle.ops.size}；组合数: #{result[:all].size}；可行组合: #{result[:feasible].size}\n"
  md << "- 备注: #{bundle.notes.join('；')}\n\n"
  if result[:best]
    b = result[:best]
    md << "## 最省已批准改动\n\n- #{b[:ids].join(' + ')}\n- 总成本: #{b[:cost]}\n\n"
    md << "## 实际解析来源\n\n#{Report.source_table(b[:resolutions], req)}\n"
  else
    md << "## 无可行组合\n\n按题面兜底要求，需维护人补批修改。已枚举组合的失败原因见 `bundle-result.json`。\n"
  end
  out_path = File.join(__dir__, 'generated-handoff.md')
  File.write(out_path, md)
  puts md
  puts "\n[bundle] 结果写入: #{File.join(__dir__, 'bundle-result.json')} / #{out_path}"
  result[:best] ? 0 : 3
end

options = {}
parser = OptionParser.new do |p|
  p.banner = 'Usage: optimizer.rb --selftest | --bundle-dir DIR [options]'
  p.on('--selftest') { options[:selftest] = true }
  p.on('--bundle-dir DIR') { |v| options[:bundle_dir] = v }
  p.on('--inventory') { options[:inventory] = true }
  p.on('--remove-source SRC') { |v| options[:remove_source] = v }
  p.on('--keep-source SRC') { |v| options[:keep_source] = v }
  p.on('--cloud-root FILE') { |v| options[:cloud_root] = v }
  p.on('--idc-root FILE') { |v| options[:idc_root] = v }
  p.on('--cloud-path PATH') { |v| options[:cloud_path] = v }
  p.on('--idc-path PATH') { |v| options[:idc_path] = v }
  p.on('--task3-path PATH') { |v| options[:task3_path] = v }
end
parser.parse!(ARGV)

if options[:selftest]
  exit(run_selftest)
elsif options[:bundle_dir]
  exit(run_bundle(options[:bundle_dir], options))
else
  puts parser.help
  exit 1
end
