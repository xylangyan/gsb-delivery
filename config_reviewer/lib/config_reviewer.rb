# frozen_string_literal: true

require "psych"

# 配置审阅器:基于 Psych 的 YAML 来源报告与局部更正工具。
#
# 支持范围:无循环、普通内置标量(字符串/整数/浮点/布尔/nil)、映射、列表,
# 以及显式 !!str 标签;别名按现有 safe_load 规则启用(aliases: true)。
# 合并键、遮蔽、别名顺序等语义与 Psych::Visitors::ToRuby#revive_hash 完全一致,
# 每个解析器都会与真实 Psych.safe_load 对拍。
module ConfigReviewer
  class Error < StandardError; end
  class UnsupportedError < Error; end # 超出支持范围的 YAML 结构
  class CycleError < Error; end       # 检测到循环别名
  class ScopeError < Error; end       # 越权编辑或范围缺失

  STR_TAG = "tag:yaml.org,2002:str"

  # merge 引用信息:该键经由哪条合并引用带来
  Via = Struct.new(:merge_line, :anchor, :anchor_line, keyword_init: true)

  # 一次键声明(本地或合并带来)。value 为该次声明赋予的值。
  Decl = Struct.new(:kind, :line, :literal, :value, :via, :origin, :value_node, keyword_init: true) do
    def local? = kind == :local
    def merge? = kind == :merge
  end

  # 一个最终键:当前有效值 + 按时间排列的全部声明(最后一个为采用者,其余被遮蔽)
  Entry = Struct.new(:value, :decls, keyword_init: true) do
    def winner = decls.last
    def shadowed = decls[0...-1]
  end

  # 一个顶层映射范围(默认表/消费映射)
  Scope = Struct.new(:name, :node, :entries, keyword_init: true) do
    def effective = entries.transform_values(&:value)
  end

  # 标量字面格式化(用于生成覆写行)
  module ScalarFormat
    module_function

    def format(value)
      case value
      when Integer, Float, true, false then value.to_s
      when nil then "null"
      when String then Psych.dump(value).sub(/\A---[ ]?/, "").sub(/\n\.\.\.\n?\z/, "").strip
      else raise UnsupportedError, "不支持的字面类型: #{value.class}"
      end
    end
  end

  # 单模式解析器:把 AST 解析为带来源声明的键条目,语义镜像 safe_load。
  class Resolver
    attr_reader :mode

    def initialize(yaml, strict_integer: false)
      @yaml = yaml
      @lines = yaml.lines
      @strict_integer = strict_integer
      @mode = strict_integer ? :strict_integer : :default
      @doc = Psych.parse(yaml)
      @scanner = Psych::ScalarScanner.new(Psych::ClassLoader.new, strict_integer: strict_integer)
      @anchors = {}
      @cache = {}
      @resolving = {}
      collect_anchors(@doc)
    end

    def mode_name = @strict_integer ? "strict_integer" : "默认整数"

    # 顶层映射:键 => Scope(映射值)或解析后的普通值
    def scopes
      root = @doc.root or return {}
      raise UnsupportedError, "顶层必须是映射" unless root.is_a?(Psych::Nodes::Mapping)

      result = {}
      root.children.each_slice(2) do |k, v|
        key = key_value(k)
        result[key] = v.is_a?(Psych::Nodes::Mapping) ? Scope.new(name: key, node: v, entries: mapping_entries(v)) : resolve_value(v)
      end
      result
    end

    # 整份文档的有效值(用于与 safe_load 对拍)
    def effective_document = resolve_value(@doc.root)

    def source_text(node)
      unless node.start_line == node.end_line
        raise UnsupportedError, "暂不支持跨行字面取源文本(line #{node.start_line + 1})"
      end

      @lines[node.start_line][node.start_column...node.end_column]
    end

    # 映射节点 => { 解析后的键 => Entry }
    def mapping_entries(node)
      return @cache[node.object_id] if @cache.key?(node.object_id)
      raise CycleError, "检测到循环别名(锚定义 line #{node.start_line + 1})" if @resolving[node.object_id]

      @resolving[node.object_id] = true
      entries = {}
      node.children.each_slice(2) do |k, v|
        key = key_value(k)
        if merge_key_node?(k, key)
          sources = merge_sources(v)
          if sources.nil? # 合并值不是映射/映射列表:镜像 Psych 的 TypeError 分支,按普通键处理
            assign(entries, key, resolve_value(v),
                   Decl.new(kind: :local, line: k.start_line + 1, literal: source_text(k),
                            value: resolve_value(v), value_node: v))
          else
            sources.each do |src_entries, via|
              via.merge_line = k.start_line + 1
              src_entries.each do |mk, me|
                assign(entries, mk, me.value,
                       Decl.new(kind: :merge, line: k.start_line + 1, literal: source_text(k),
                                value: me.value, via: via, origin: me.winner))
              end
            end
          end
        else
          assign(entries, key, resolve_value(v),
                 Decl.new(kind: :local, line: k.start_line + 1, literal: source_text(k),
                          value: resolve_value(v), value_node: v))
        end
      end
      @cache[node.object_id] = entries
    ensure
      @resolving.delete(node.object_id)
    end

    private

    def assign(entries, key, value, decl)
      if (e = entries[key])
        e.decls << decl
        e.value = value
      else
        entries[key] = Entry.new(value: value, decls: [decl])
      end
    end

    # 镜像 revive_hash:键解析为 '<<' 且未显式标 !!str 即为合并键
    def merge_key_node?(key_node, resolved_key)
      resolved_key == "<<" && key_node.tag != STR_TAG
    end

    # 返回按赋值顺序排列的 [源条目, Via] 列表;不可合并时返回 nil。
    # 别名列表按 Psych 语义逆序合并(列表中靠前的别名优先)。
    def merge_sources(v)
      case v
      when Psych::Nodes::Alias
        target = @anchors[v.anchor] or raise Error, "未定义的别名 *#{v.anchor}"
        return nil unless target.is_a?(Psych::Nodes::Mapping)

        [[mapping_entries(target), Via.new(anchor: v.anchor, anchor_line: target.start_line + 1)]]
      when Psych::Nodes::Mapping
        [[mapping_entries(v), Via.new(anchor: nil, anchor_line: v.start_line + 1)]]
      when Psych::Nodes::Sequence
        list = []
        v.children.reverse_each do |el|
          case el
          when Psych::Nodes::Alias
            target = @anchors[el.anchor] or raise Error, "未定义的别名 *#{el.anchor}"
            return nil unless target.is_a?(Psych::Nodes::Mapping)

            list << [mapping_entries(target), Via.new(anchor: el.anchor, anchor_line: target.start_line + 1)]
          when Psych::Nodes::Mapping
            list << [mapping_entries(el), Via.new(anchor: nil, anchor_line: el.start_line + 1)]
          else
            return nil
          end
        end
        list
      end
    end

    def key_value(node)
      raise UnsupportedError, "仅支持标量键(line #{node.start_line + 1})" unless node.is_a?(Psych::Nodes::Scalar)

      scalar_value(node)
    end

    def scalar_value(node)
      if node.tag
        case node.tag
        when STR_TAG then return node.value
        when "tag:yaml.org,2002:int" then return Integer(node.value.delete("_,"))
        when "tag:yaml.org,2002:float" then return Float(node.value)
        when "tag:yaml.org,2002:bool" then return %w[true True].include?(node.value)
        when "tag:yaml.org,2002:null" then return nil
        else
          raise UnsupportedError, "仅支持 !!str/!!int/!!float/!!bool/!!null 显式标签(line #{node.start_line + 1}: #{node.tag})"
        end
      end
      value = @scanner.tokenize(node.value)
      unless value.nil? || value.is_a?(String) || value.is_a?(Integer) || value.is_a?(Float) ||
             value == true || value == false
        raise UnsupportedError, "仅支持普通内置标量(line #{node.start_line + 1}: #{value.class})"
      end

      value
    end

    def resolve_value(node)
      case node
      when Psych::Nodes::Scalar then scalar_value(node)
      when Psych::Nodes::Alias
        target = @anchors[node.anchor] or raise Error, "未定义的别名 *#{node.anchor}"

        resolve_value(target)
      when Psych::Nodes::Mapping
        mapping_entries(node).transform_values(&:value)
      when Psych::Nodes::Sequence
        node.children.map { |c| resolve_value(c) }
      else
        raise UnsupportedError, "不支持的节点类型: #{node.class}"
      end
    end

    def collect_anchors(node, &block)
      return unless node
      return if node.is_a?(Psych::Nodes::Alias) # 别名节点的 anchor 是引用名,不是定义

      @anchors[node.anchor] = node if node.respond_to?(:anchor) && node.anchor
      node.children.each { |c| collect_anchors(c, &block) } if node.respond_to?(:children) && node.children
    end
  end

  # 文本编辑(保持注释与未授权区域不变)
  class Editor
    Edit = Struct.new(:kind, :line, :start_col, :end_line, :end_col, :text, :seq, keyword_init: true)

    def initialize(yaml)
      @lines = yaml.lines
    end

    def apply(edits)
      lines = @lines.dup
      replacements, insertions = edits.partition { |e| e.kind == :replace }
      replacements.each_with_index { |e, i| e.seq = i }
      insertions.each_with_index { |e, i| e.seq = i }
      replacements.sort_by { |e| [e.line, e.start_col] }.reverse_each do |e|
        raise UnsupportedError, "暂不支持跨行替换(line #{e.line + 1})" unless e.line == e.end_line

        lines[e.line] = lines[e.line][0...e.start_col] + e.text + lines[e.line][e.end_col..]
      end
      insertions.sort_by { |e| [e.line, e.seq] }.reverse_each do |e|
        lines.insert(e.line + 1, e.text)
      end
      lines.join
    end
  end

  # 由签单变更生成文本编辑,全部限制在指定消费范围内
  class ChangeBuilder
    def initialize(resolver)
      @resolver = resolver
    end

    # 返回 [edits, 描述列表]
    def build(target, changes)
      scope = @resolver.scopes[target] or raise ScopeError, "配置中未找到消费范围: #{target}"
      raise ScopeError, "目标不是映射: #{target}" unless scope.is_a?(Scope)

      node = scope.node
      span = (node.start_line + 1)..(node.children.last.end_line + 1)
      edits = []
      descs = []
      changes.each do |ch|
        case ch["op"]
        when "set"
          lit = ch["key"].to_s
          val = ch["value"]
          decl = find_local_decl(scope, lit)
          if decl
            vn = decl.value_node
            unless vn.is_a?(Psych::Nodes::Scalar)
              raise UnsupportedError, "键 `#{lit}` 的现值不是标量,无法就地改写(line #{decl.line})"
            end

            edits << Editor::Edit.new(kind: :replace, line: vn.start_line, start_col: vn.start_column,
                                      end_line: vn.end_line, end_col: vn.end_column,
                                      text: ScalarFormat.format(val))
            descs << "就地改写 line #{decl.line} 字面 `#{lit}` 的值 → #{ScalarFormat.format(val)}"
          else
            indent = " " * node.children.first.start_column
            line = node.children.last.end_line
            text = "#{indent}#{lit}: #{ScalarFormat.format(val)}\n"
            edits << Editor::Edit.new(kind: :insert, line: line, text: text)
            descs << "插入局部覆写(新 line #{line + 2}): `#{lit}: #{ScalarFormat.format(val)}`"
          end
        when "rewrite_alias"
          from = ch["from"].to_s
          to = ch["to"].to_s
          found = []
          walk(node) { |n| found << n if n.is_a?(Psych::Nodes::Alias) && n.anchor == from }
          raise ScopeError, "范围 #{target} 内未找到别名 *#{from}" if found.empty?

          found.each do |a|
            edits << Editor::Edit.new(kind: :replace, line: a.start_line, start_col: a.start_column,
                                      end_line: a.end_line, end_col: a.end_column, text: "*#{to}")
          end
          descs << "重写别名 *#{from} → *#{to}(#{found.map { |a| "line #{a.start_line + 1}" }.join(', ')})"
        else
          raise Error, "未知操作: #{ch['op'].inspect}"
        end
      end
      edits.each do |e|
        ln = e.line + 1
        unless span.cover?(ln) || (e.kind == :insert && ln == span.end + 1)
          raise ScopeError, "越权编辑: line #{ln} 超出授权范围 #{target}(lines #{span})"
        end
      end
      [edits, descs]
    end

    private

    def find_local_decl(scope, literal)
      scope.entries.values
           .flat_map(&:decls)
           .select { |d| d.local? && d.literal == literal && d.value_node }
           .max_by(&:line)
    end

    def walk(node, &block)
      yield node
      node.children.each { |c| walk(c, &block) } if node.respond_to?(:children) && node.children
    end
  end

  # 双口验证:应用签单后,用默认整数模式与 strict_integer 各验一次
  class Verifier
    MISSING = Object.new.freeze

    ModeCheck = Struct.new(:expect_results, :signature_results, :unsigned_diffs, keyword_init: true) do
      def ok?
        expect_results.all? { |r| r[:ok] } &&
          signature_results.all? { |r| r[:ok] } &&
          unsigned_diffs.empty?
      end
    end

    Report = Struct.new(:target, :corrected_yaml, :edit_descs, :parity, :modes, :joint,
                        :conflicts, :comments_preserved, keyword_init: true)

    def initialize(yaml, signoff_path)
      @yaml = yaml
      @signoff = {
        default: load_signoff(signoff_path, strict_integer: false),
        strict: load_signoff(signoff_path, strict_integer: true),
      }
    end

    def run
      res_old = { default: Resolver.new(@yaml), strict: Resolver.new(@yaml, strict_integer: true) }
      target = @signoff[:default]["target"] or raise Error, "签单缺少 target"
      edits, descs = ChangeBuilder.new(res_old[:default]).build(target, @signoff[:default]["changes"] || [])
      corrected = Editor.new(@yaml).apply(edits)

      res_new = { default: Resolver.new(corrected), strict: Resolver.new(corrected, strict_integer: true) }
      parity = {
        default: res_new[:default].effective_document == Psych.safe_load(corrected, aliases: true),
        strict: res_new[:strict].effective_document == Psych.safe_load(corrected, aliases: true, strict_integer: true),
      }
      modes = {
        default: check_mode(res_old[:default], res_new[:default], @signoff[:default], target),
        strict: check_mode(res_old[:strict], res_new[:strict], @signoff[:strict], target),
      }
      joint = modes.values.all?(&:ok?)
      conflicts = joint ? [] : analyze_conflicts(res_new, corrected, target, modes)

      Report.new(target: target, corrected_yaml: corrected, edit_descs: descs, parity: parity,
                 modes: modes, joint: joint, conflicts: conflicts,
                 comments_preserved: comments_preserved?(@yaml, corrected))
    end

    private

    def load_signoff(path, strict_integer:)
      Psych.safe_load(File.read(path), aliases: true, strict_integer: strict_integer)
    end

    def scope_effective(resolver, name)
      scope = resolver.scopes[name]
      scope.is_a?(Scope) ? scope.effective : MISSING
    end

    def check_mode(old_res, new_res, signoff, target)
      expect_results = (signoff["expect"] || {}).map do |k, v|
        eff = scope_effective(new_res, target)
        got = eff == MISSING ? MISSING : eff.fetch(k) { MISSING }
        { key: k, want: v, got: got, ok: got == v }
      end
      signature_results = (signoff["signature"] || {}).flat_map do |sname, kv|
        eff = scope_effective(new_res, sname)
        kv.map do |k, v|
          got = eff == MISSING ? MISSING : eff.fetch(k) { MISSING }
          { scope: sname, key: k, want: v, got: got, ok: got == v }
        end
      end
      allowed = (signoff["expect"] || {}).keys
      unsigned = []
      old_res.scopes.each do |name, old_scope|
        next unless old_scope.is_a?(Scope)

        new_scope = new_res.scopes[name]
        new_eff = new_scope.is_a?(Scope) ? new_scope.effective : MISSING
        diff_maps(old_scope.effective, new_eff).each do |k, ov, nv|
          next if name == target && allowed.include?(k)

          unsigned << { scope: name, key: k, old: ov, new: nv }
        end
      end
      ModeCheck.new(expect_results: expect_results, signature_results: signature_results,
                    unsigned_diffs: unsigned)
    end

    def diff_maps(old, new)
      return old.map { |k, v| [k, v, MISSING] } if new == MISSING

      (old.keys | new.keys).filter_map do |k|
        ov = old.fetch(k) { MISSING }
        nv = new.fetch(k) { MISSING }
        [k, ov, nv] unless ov == nv
      end
    end

    # 对未通过的期望键做"假设性覆写"分析:若强行在该口达成目标,另一口是否会额外改变未签值
    def analyze_conflicts(res_new, corrected, target, modes)
      conflicts = []
      %i[default strict].each do |mode|
        other = mode == :default ? :strict : :default
        modes[mode].expect_results.reject { |r| r[:ok] }.each do |r|
          key = r[:key]
          resolver = res_new[mode]
          scope = resolver.scopes[target]
          entry = scope.is_a?(Scope) ? scope.entries[key] : nil
          hypo = hypo_edit(scope, entry, key, r[:want])
          hypo_yaml = Editor.new(corrected).apply([hypo[:edit]])
          hypo_res = { default: Resolver.new(hypo_yaml), strict: Resolver.new(hypo_yaml, strict_integer: true) }
          hypo_modes = {
            default: check_mode(res_new[:default], hypo_res[:default], @signoff[:default], target),
            strict: check_mode(res_new[:strict], hypo_res[:strict], @signoff[:strict], target),
          }
          conflicts << {
            mode: mode, key: key, want: r[:want], got: r[:got],
            chain: entry,
            hypo_desc: hypo[:desc],
            hypo_fixes_mode: hypo_modes[mode].expect_results.all? { |x| x[:ok] },
            hypo_other_unsigned: hypo_modes[other].unsigned_diffs,
            hypo_other_ok: hypo_modes[other].ok?,
            other_resolver: hypo_res[other],
            other_mode: other,
          }
        end
      end
      conflicts
    end

    # 为在指定口达成目标所需的最小覆写:就地改写当前胜出声明,或在范围末尾插入覆写
    def hypo_edit(scope, entry, key, want)
      winner = entry&.winner
      if winner&.local? && winner.value_node.is_a?(Psych::Nodes::Scalar)
        vn = winner.value_node
        { edit: Editor::Edit.new(kind: :replace, line: vn.start_line, start_col: vn.start_column,
                                 end_line: vn.end_line, end_col: vn.end_column,
                                 text: ScalarFormat.format(want)),
          desc: "就地改写当前胜出声明 line #{winner.line} 字面 `#{winner.literal}` → #{ScalarFormat.format(want)}" }
      else
        node = scope.node
        indent = " " * node.children.first.start_column
        line = node.children.last.end_line
        text = "#{indent}#{ScalarFormat.format(key)}: #{ScalarFormat.format(want)}\n"
        { edit: Editor::Edit.new(kind: :insert, line: line, text: text),
          desc: "在范围末尾插入覆写 `#{ScalarFormat.format(key)}: #{ScalarFormat.format(want)}`" }
      end
    end

    def comments_preserved?(before, after)
      comments = ->(text) { text.lines.select { |l| l.strip.start_with?("#") } }
      comments.(before) == comments.(after)
    end
  end

  # 报告渲染
  module Reporter
    module_function

    def decl_text(decl)
      if decl.local?
        "本地声明 line #{decl.line} 字面 `#{decl.literal}`"
      else
        via = decl.via
        src = via.anchor ? "经 *#{via.anchor}(锚定义 line #{via.anchor_line})" : "经内联映射(line #{via.anchor_line})"
        "合并键 line #{via.merge_line} `<<` #{src};原声明 → #{decl_text(decl.origin)}"
      end
    end

    def value_text(v)
      v.equal?(Verifier::MISSING) ? "(缺失)" : v.inspect
    end

    # 单模式来源报告
    def source_report(resolver)
      out = +""
      resolver.scopes.each do |name, scope|
        next unless scope.is_a?(Scope)

        node = scope.node
        out << "[#{name}](lines #{node.start_line + 1}-#{node.children.last.end_line + 1})\n"
        scope.entries.each do |key, entry|
          out << "  #{key.inspect} => #{entry.value.inspect}\n"
          out << "    采用: #{decl_text(entry.winner)}(值 #{entry.value.inspect})\n"
          entry.shadowed.each do |d|
            out << "    被遮蔽: #{decl_text(d)}(值 #{d.value.inspect})\n"
          end
        end
        merge_lines, str_lines = merge_key_lines(scope)
        unless merge_lines.empty? || str_lines.empty?
          out << "    语法辨析: line #{merge_lines.join('/line ')} 的 `<<` 是合并键(无 !!str 标签);" \
                 "line #{str_lines.join('/line ')} 的 `<<` 带 !!str 标签,是普通字符串键 \"<<\" —— 显示相同,语法不同义\n"
        end
      end
      out
    end

    #  scopes 内合并键行与 !!str 字符串键 "<<" 行
    def merge_key_lines(scope)
      merge_lines = []
      str_lines = []
      scope.node.children.each_slice(2) do |k, _v|
        next unless k.is_a?(Psych::Nodes::Scalar) && k.value == "<<"

        (k.tag == STR_TAG ? str_lines : merge_lines) << (k.start_line + 1)
      end
      [merge_lines, str_lines]
    end

    # 双口键面分歧:同一批字面在两口中分组不同
    def divergence_report(res_a, res_b)
      out = +""
      res_a.scopes.each do |name, scope_a|
        next unless scope_a.is_a?(Scope)

        scope_b = res_b.scopes[name]
        next unless scope_b.is_a?(Scope)

        la = local_literals(scope_a)
        lb = local_literals(scope_b)
        literals = la.keys & lb.keys
        groups_a = literals.group_by { |lit| la[lit][:key] }.values.select { |g| g.size > 1 }
        groups_b = literals.group_by { |lit| lb[lit][:key] }.values.select { |g| g.size > 1 }
        divergent = (groups_a + groups_b).uniq.select do |g|
          keys_a = g.map { |lit| la[lit][:key] }.uniq
          keys_b = g.map { |lit| lb[lit][:key] }.uniq
          keys_a.size > 1 || keys_b.size > 1 || g.size > 1
        end
        divergent.each do |group|
          desc = group.map { |lit| "`#{lit}`(line #{la[lit][:line]})" }.join(" 与 ")
          out << "[#{name}] 字面 #{desc}:\n"
          [[res_a, scope_a, la], [res_b, scope_b, lb]].each do |res, scope, lmap|
            keys = group.map { |lit| lmap[lit][:key] }.uniq
            if keys.size == 1
              entry = scope.entries[keys.first]
              out << "  #{res.mode_name}模式: 同键 #{keys.first.inspect} → 采用 line #{entry.winner.line} " \
                     "`#{entry.winner.literal}`(值 #{entry.value.inspect})"
              entry.shadowed.each do |d|
                out << ";被遮蔽 line #{d.line} `#{d.literal}`(值 #{d.value.inspect})"
              end
              out << "\n"
            else
              parts = keys.map do |k|
                entry = scope.entries[k]
                "#{k.inspect} => #{entry.value.inspect}(line #{entry.winner.line} `#{entry.winner.literal}`)"
              end
              out << "  #{res.mode_name}模式: 各自独立 → #{parts.join(';')}\n"
            end
          end
        end
      end
      out
    end

    def local_literals(scope)
      h = {}
      scope.entries.each do |key, entry|
        entry.decls.each do |d|
          h[d.literal] = { key: key, line: d.line } if d.local?
        end
      end
      h
    end

    def verify_report(report)
      out = +""
      out << "授权范围: #{report.target}\n"
      report.edit_descs.each { |d| out << "应用编辑: #{d}\n" }
      out << "注释保留: #{report.comments_preserved ? '是' : '否(异常!)'}\n"
      out << "解析器对拍: 默认口 #{report.parity[:default] ? '一致' : '不一致!'} / " \
           "strict_integer 口 #{report.parity[:strict] ? '一致' : '不一致!'}\n"
      [[:default, "默认整数"], [:strict, "strict_integer"]].each do |mode, label|
        mc = report.modes[mode]
        out << "[#{label}模式]\n"
        mc.expect_results.each do |r|
          out << "  期望 #{r[:key].inspect} => #{r[:want].inspect}: #{r[:ok] ? '✓' : "✗(实际 #{value_text(r[:got])})"}\n"
        end
        mc.signature_results.group_by { |r| r[:scope] }.each do |sname, rs|
          ok = rs.all? { |r| r[:ok] }
          out << "  签值 #{sname}: #{ok ? '✓' : '✗'}\n"
          rs.reject { |r| r[:ok] }.each do |r|
            out << "    #{r[:key].inspect}: 签 #{r[:want].inspect} ≠ 实际 #{value_text(r[:got])}\n"
          end
        end
        if mc.unsigned_diffs.empty?
          out << "  未签值差异: 无\n"
        else
          mc.unsigned_diffs.each do |d|
            out << "  未签值差异: #{d[:scope]} 键 #{d[:key].inspect}: #{value_text(d[:old])} → #{value_text(d[:new])}\n"
          end
        end
      end
      if report.joint
        out << "结论: 两口联合满足 ✓\n"
      else
        out << "结论: 不可联合满足 ✗\n"
        report.conflicts.each do |c|
          out << "  键 #{c[:key].inspect}(#{mode_label(c[:mode])}口未达期望 #{c[:want].inspect},实际 #{value_text(c[:got])})\n"
          out << "    #{mode_label(c[:mode])}口遮蔽链: #{chain_text(c[:chain])}\n"
          out << "    若强行在该口达成(#{c[:hypo_desc]}):\n"
          if c[:hypo_other_unsigned].empty?
            out << "    → 另一口无未签值变化,存在可联合满足的替代命令\n"
          else
            c[:hypo_other_unsigned].each do |d|
              out << "    → #{mode_label(c[:other_mode])}口未签键 #{d[:key].inspect} 将由 " \
                     "#{value_text(d[:old])} 变为 #{value_text(d[:new])}\n"
              other_scope = c[:other_resolver].scopes[d[:scope]]
              if other_scope.is_a?(Scope) && (e = other_scope.entries[d[:key]])
                out << "      #{mode_label(c[:other_mode])}口遮蔽链: #{chain_text(e)}\n"
              end
            end
            out << "    → 不可联合满足的键: #{c[:key].inspect}(#{mode_label(c[:mode])}口)/ " \
                 "#{c[:hypo_other_unsigned].map { |d| d[:key].inspect }.join(', ')}(#{mode_label(c[:other_mode])}口)\n"
          end
        end
      end
      out
    end

    def chain_text(entry)
      return "(该键在此口不存在)" unless entry

      parts = ["采用 line #{entry.winner.line} `#{entry.winner.literal}`"]
      entry.shadowed.reverse_each { |d| parts << "被遮蔽 line #{d.line} `#{d.literal}`" }
      parts.join(" ⊃ ")
    end

    def mode_label(mode) = mode == :default ? "默认" : "strict_integer"

    # 出件有效匹配:每个最终键及其源行
    def effective_match_report(resolver, scopes_of_interest = nil)
      out = +""
      resolver.scopes.each do |name, scope|
        next unless scope.is_a?(Scope)
        next if scopes_of_interest && !scopes_of_interest.include?(name)

        out << "  [#{name}]\n"
        scope.entries.each do |key, entry|
          w = entry.winner
          src = w.local? ? "源 line #{w.line}" : "源 line #{w.line}(合并;原声明 line #{origin_line(w)})"
          out << "    #{key.inspect} => #{entry.value.inspect}  (#{src})\n"
        end
      end
      out
    end

    def origin_line(decl)
      d = decl
      d = d.origin while d.merge?
      d.line
    end
  end
end
