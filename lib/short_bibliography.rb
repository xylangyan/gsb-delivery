# frozen_string_literal: true

require 'json'
require 'set'
require 'optparse'

module ShortBibliography
  VERSION = '1.0.0'

  class InputError < StandardError; end
  class BlockedEdition < StandardError
    attr_reader :result

    def initialize(result)
      @result = result
      super("joint short edition blocked by #{result['blockers'].size} sign-off(s)")
    end
  end

  module Aliases
    RECORD_ID = %w[id record_id recordId key identifier 记录号 编号 原件号 主键].freeze
    RECORD_GROUP = %w[group group_id groupId registration_group register_group
                      登记组 分组 组号 组别 所属组].freeze
    RECORD_ORDER = %w[order sequence seq position sort_index sort index 次序 顺序 组内次序 排序].freeze
    RECORD_COST = %w[cost fee price charge retrieval_cost delivery_cost
                     出件费用 费用 成本 出件成本].freeze
    RECORD_APPROVED = %w[approved is_approved approved_flag approval approval_status
                         审批 审批状态 经过审批 是否已审批].freeze
    RECORD_SOURCE = %w[source provenance origin provenance_ref
                       出处 来源 馆藏 来源出处].freeze
    RECORD_TYPE = %w[type entry_type bib_type document_type kind 类型 文献类型].freeze
    RECORD_BIBKEY = %w[bibkey citation_key cite_key bibtex_key 引用键].freeze
    RECORD_FIELDS = %w[fields attributes values data bibliographic_fields
                       字段 书目字段 著录字段].freeze

    MACHINE_ID = %w[id machine_id terminal_id station_id 查阅机号 查阅台号 机器号].freeze
    MACHINE_LABEL = %w[label name title description 名称 型号 年代 说明].freeze
    MACHINE_SEARCHES = %w[searches queries search_list conditions_list
                          检索列表 检索式 检索任务].freeze
    MACHINE_QUERY = %w[query conditions search fields search_fields criteria
                       检索字段 检索条件 查询条件 查询 字段条件].freeze
    MACHINE_MATCHES = %w[matches matched_records matched_record_ids hits result_ids
                         匹配记录 命中记录 命中 结果记录].freeze

    SEARCH_ID = %w[id search_id query_id 检索号 检索编号].freeze
    SEARCH_GROUP = %w[group group_id registration_group 登记组 组].freeze
    SEARCH_CONDITIONS = %w[fields query conditions criteria search_fields
                           检索字段 检索条件 查询条件].freeze
    SEARCH_MATCHES = %w[matches matched_records hits 命中记录 匹配记录].freeze

    LOCK_ID = %w[id lock_id ticket_id signoff_id confirmation_id 签单号 锁定号 编号].freeze
    LOCK_MACHINE = %w[machine machine_id terminal terminal_id station 查阅机 查阅台 检索台 机器].freeze
    LOCK_GROUP = %w[group group_id registration_group 登记组 组 组别].freeze
    LOCK_RECORD = %w[record record_id locked_record locked_record_id first first_record
                     first_record_id signed_record 首条 首条记录 锁定记录 签认记录 签认首条].freeze
    LOCK_SEARCH = %w[search search_id query_id 检索 检索任务].freeze
    LOCK_STATE = %w[state status lock_state 状态].freeze

    TOP_RECORDS = %w[records record_list items entries originals bibliography
                     原件 原记录 记录 书目 缩编书目].freeze
    TOP_MACHINES = %w[machines terminals stations readers catalogs
                      查阅机 查阅台 检索台 查阅台机器 机器 终端].freeze
    TOP_GROUPS = %w[groups registration_groups register_groups
                    登记组 分组 组].freeze
    TOP_LOCKS = %w[locks lock_tickets signoffs sign_off confirmations tickets
                   签单 签认 锁定 锁定首条 首条锁定 已签认].freeze
    TOP_SUSPENDED = %w[suspended_locks suspended_lock_ids suspended suspension holds
                       挂起 挂起签单 挂起的签单 暂停签单].freeze
    TOP_SEALED = %w[sealed_volumes sealed sealed_batches sealed_editions
                    previous_editions prior_editions prior 已封卷 封卷 既有短本 历史短本 封卷批次].freeze
    TOP_OPTIONS = %w[options settings config parameters 选项 配置 参数].freeze
    TOP_QUERY = %w[query default_query common_query search 检索 公共检索条件].freeze

    FIELD_ALIASES = {
      'title' => %w[title name book_title 题名 书名 标题 名称],
      'volume' => %w[volume vol volume_number 卷号 卷 卷次 卷数],
      'year' => %w[year date publication_year pub_year 年份 年 出版年 出版年份],
      'author' => %w[author authors writer 作者 著者],
      'editor' => %w[editor editors 编者],
      'publisher' => %w[publisher press publishing_house 出版者 出版社],
      'address' => %w[address place publication_place 出版地 地址],
      'edition' => %w[edition ed 版次 版本],
      'pages' => %w[pages page 页码],
      'isbn' => %w[isbn ISBN 国际标准书号],
      'series' => %w[series 丛书 丛编],
      'number' => %w[number issue 期号 期],
      'month' => %w[month 月 月份],
      'note' => %w[note notes remark 备注 附注],
      'source' => %w[source provenance origin 出处 来源]
    }.freeze

    module_function

    def pick(hash, names)
      return nil unless hash.is_a?(Hash)

      names.each do |name|
        return hash[name] if hash.key?(name)
        sym = name.to_sym
        return hash[sym] if hash.key?(sym)
      end
      nil
    end

    def stringify_keys(value)
      case value
      when Hash
        value.each_with_object({}) do |(key, val), out|
          out[key.to_s] = stringify_keys(val)
        end
      when Array
        value.map { |item| stringify_keys(item) }
      else
        value
      end
    end

    def truthy?(value)
      return true if value == true
      return false if value == false || value.nil?

      normalized = value.to_s.strip.downcase
      %w[true yes y 1 t approved ok 已审批 经过审批 审批通过 是 有效].include?(normalized)
    end

    def integer_like?(value)
      value.is_a?(Integer) || (value.is_a?(String) && value.match?(/\A[+-]?\d+\z/))
    end

    def canonical_number(value)
      return value if value.is_a?(Integer)

      text = value.to_s.strip
      if text.match?(/\A[+-]?\d+\z/)
        text.to_i
      elsif text.match?(/\A[+-]?\d+(\.\d+)?\z/)
        text.to_f
      else
        value
      end
    end

    def normalize_text(value)
      return nil if value.nil?

      text =
        case value
        when String then value
        when Array then value.map { |item| normalize_text(item) }.compact.join(' ')
        else value.to_s
        end
      text = text.strip.gsub(/\s+/, ' ')
      text.empty? ? nil : text
    end
  end

  class Matcher
    def initialize(normalization: 'smart')
      @normalization = normalization.to_s
    end

    def match?(record_value, operator, expected)
      case operator.to_s
      when 'present', 'exists', 'has'
        !blank?(record_value)
      when 'neq', 'not_eq', '!='
        !equal_value?(record_value, expected)
      when 'in', 'any', 'among'
        Array(expected).any? { |candidate| equal_value?(record_value, candidate) }
      when 'contains', 'like', 'includes'
        needle = normalize_for_compare(expected)
        haystack = normalize_for_compare(record_value)
        !needle.nil? && !haystack.nil? && haystack.include?(needle)
      when 'prefix', 'starts_with', 'startswith'
        needle = normalize_for_compare(expected)
        haystack = normalize_for_compare(record_value)
        !needle.nil? && !haystack.nil? && haystack.start_with?(needle)
      else
        equal_value?(record_value, expected)
      end
    end

    def equal_value?(actual, expected)
      return true if actual.nil? && expected.nil?
      return false if actual.nil? || expected.nil?

      if @normalization == 'exact'
        return normalize_text(actual) == normalize_text(expected)
      end

      actual_num = Aliases.canonical_number(actual)
      expected_num = Aliases.canonical_number(expected)
      return true if actual_num.is_a?(Numeric) && expected_num.is_a?(Numeric) &&
                     actual_num == expected_num

      a = normalize_for_compare(actual)
      b = normalize_for_compare(expected)
      return false if a.nil? || b.nil?

      a == b
    end

    private

    def blank?(value)
      value.nil? || (value.is_a?(String) && value.strip.empty?) ||
        (value.is_a?(Array) && value.empty?)
    end

    def normalize_for_compare(value)
      text = Aliases.normalize_text(value)
      return nil if text.nil?

      text = text.downcase if @normalization != 'exact'
      text.gsub!(/[\s　]+/, '') if @normalization == 'smart' || @normalization == 'compact'
      text
    end
  end

  class ExactCover
    DEFAULT_NODE_LIMIT = 2_000_000

    Result = Struct.new(:selected, :cost, :exact, :nodes, :lower_bound, keyword_init: true)

    def self.solve(req_count, record_ids, cover_masks, costs, forced, forbidden,
                   node_limit: DEFAULT_NODE_LIMIT)
      new(req_count, record_ids, cover_masks, costs, forced, forbidden, node_limit).solve
    end

    def initialize(req_count, record_ids, cover_masks, costs, forced, forbidden, node_limit)
      @req_count = req_count
      @record_ids = record_ids
      @cover = cover_masks
      @costs = costs
      @forced = forced.to_set
      @forbidden = forbidden.to_set
      @node_limit = node_limit
      @full_mask = req_count.zero? ? 0 : (1 << req_count) - 1
      @candidates = Array.new(req_count) { [] }
      @propagation_failed = false
      build_candidates
    end

    def solve
      return nil if @forced.any? { |id| @forbidden.include?(id) || !@costs.key?(id) }

      selected = @forced.to_a
      mask = cover_mask_of(selected)
      return Result.new(selected: selected, cost: total_cost(selected), exact: true,
                        nodes: 0, lower_bound: total_cost(selected)) if mask == @full_mask

      mask = propagate_singletons!(selected, mask)
      return nil if @propagation_failed

      if mask == @full_mask
        return Result.new(selected: selected, cost: total_cost(selected), exact: true,
                          nodes: 0, lower_bound: total_cost(selected))
      end

      greedy_set, greedy_cost = greedy_solution(selected, mask)
      @best_set = greedy_set
      @best_cost = greedy_cost
      @nodes = 0
      @exact = true
      @memo = {}

      dfs(mask, selected, total_cost(selected))

      Result.new(selected: @best_set, cost: @best_cost, exact: @exact,
                 nodes: @nodes,
                 lower_bound: total_cost(selected) + packing_lower_bound(mask))
    end

    private

    def build_candidates
      @cover.each do |record_id, mask|
        next if @forbidden.include?(record_id)

        @req_count.times do |req_index|
          @candidates[req_index] << record_id if (mask >> req_index & 1) == 1
        end
      end
    end

    def cover_mask_of(ids)
      ids.reduce(0) { |mask, id| mask | (@cover[id] || 0) }
    end

    def total_cost(ids)
      ids.sum { |id| @costs[id] || 0 }
    end

    def propagate_singletons!(selected, mask)
      loop do
        changed = false
        @req_count.times do |req_index|
          next if (mask >> req_index & 1) == 1

          options = @candidates[req_index].reject { |id| selected.include?(id) }
          if options.empty?
            @propagation_failed = true
            return mask
          end
          next unless options.size == 1

          record_id = options.first
          selected << record_id unless selected.include?(record_id)
          mask |= @cover[record_id]
          changed = true
        end
        break unless changed
      end
      mask
    end

    def greedy_solution(seed_selected, seed_mask)
      best = nil
      [ratio_greedy(seed_selected, seed_mask), mrv_greedy(seed_selected, seed_mask)].each do |candidate|
        next if candidate.nil?

        cost = total_cost(candidate)
        best = candidate if best.nil? || cost < total_cost(best)
      end
      [best || seed_selected, total_cost(best || seed_selected)]
    end

    def ratio_greedy(seed_selected, seed_mask)
      chosen = seed_selected.dup
      mask = seed_mask
      loop do
        missing = missing_requirements(mask)
        break if missing.empty?

        options = witness_records(missing, chosen)
        return nil if options.empty?

        pick = options.min_by do |id|
          gain = popcount(@cover[id] & ~mask)
          cost = @costs[id] || 0
          ratio = gain.zero? ? Float::INFINITY : cost / gain.to_f
          [ratio, -gain, cost, id.to_s]
        end
        chosen << pick
        mask |= @cover[pick]
      end
      chosen
    end

    def mrv_greedy(seed_selected, seed_mask)
      chosen = seed_selected.dup
      mask = seed_mask
      loop do
        missing = missing_requirements(mask)
        break if missing.empty?

        req_index = missing.min_by { |u| @candidates[u].size }
        options = @candidates[req_index].reject { |id| chosen.include?(id) }
        return nil if options.empty?

        pick = options.min_by { |id| [@costs[id] || 0, -popcount(@cover[id] & ~mask), id.to_s] }
        chosen << pick
        mask |= @cover[pick]
      end
      chosen
    end

    def witness_records(missing, chosen)
      records = Set.new
      missing.each { |u| @candidates[u].each { |id| records.add(id) unless chosen.include?(id) } }
      records.to_a
    end

    def missing_requirements(mask)
      (0...@req_count).reject { |u| (mask >> u & 1) == 1 }
    end

    def dfs(mask, chosen, current_cost)
      @nodes += 1
      if @nodes > @node_limit
        @exact = false
        return
      end

      if mask == @full_mask
        if current_cost < @best_cost
          @best_cost = current_cost
          @best_set = chosen.dup
        end
        return
      end

      previous = @memo[mask]
      if previous && previous <= current_cost
        return
      end
      @memo[mask] = current_cost

      return if current_cost >= @best_cost

      bound = packing_lower_bound(mask)
      return if current_cost + bound >= @best_cost

      req_index = missing_requirements(mask).min_by { |u| @candidates[u].size }
      options = @candidates[req_index].reject { |id| chosen.include?(id) }
      options.sort_by! { |id| [@costs[id] || 0, -popcount(@cover[id] & ~mask), id.to_s] }

      options.each do |record_id|
        dfs(mask | @cover[record_id], chosen + [record_id], current_cost + (@costs[record_id] || 0))
        return if @nodes > @node_limit
      end
    end

    def packing_lower_bound(mask)
      packed_records = Set.new
      bound = 0
      missing_requirements(mask)
        .sort_by { |u| @candidates[u].size }
        .each do |u|
          candidates = @candidates[u]
          next if candidates.empty?
          next if candidates.any? { |id| packed_records.include?(id) }

          bound += candidates.map { |id| @costs[id] || 0 }.min
          candidates.each { |id| packed_records.add(id) }
        end
      bound
    end

    def popcount(value)
      value.to_s(2).count('1')
    end
  end

  class Planner
    def initialize(raw_input, options = {})
      @input = Aliases.stringify_keys(raw_input.respond_to?(:to_h) ? raw_input.to_h : raw_input)
      @options = (@input['options'].is_a?(Hash) ? @input['options'] : {}).merge(options)
      @normalization = @options['normalization'] || @options[:normalization] || 'smart'
      @node_limit = (@options['node_limit'] || @options[:node_limit] || ExactCover::DEFAULT_NODE_LIMIT).to_i
      @matcher = Matcher.new(normalization: @normalization)
      @records = {}
      @record_order = []
      @groups = []
      @machines = []
      @searches = []
      @locks = []
      @suspended_ids = Set.new
      @sealed_summary = []
    end

    def plan
      load_groups
      load_records
      load_sealed_volumes
      load_machines_and_searches
      load_locks
      evaluate_locks
      solve_edition
      build_report
      result
    end

    private

    attr_reader :input, :records, :groups, :machines, :searches, :locks

    def load_groups
      raw_groups = Aliases.pick(input, Aliases::TOP_GROUPS) || []
      Array(raw_groups).each do |group|
        if group.is_a?(Hash)
          add_group(Aliases.pick(group, %w[id group_id name 登记组 组号])&.to_s,
                    Aliases.pick(group, %w[name title label 名称]))
        else
          add_group(group.to_s, nil)
        end
      end
    end

    def add_group(id, label)
      return if id.nil? || id.to_s.empty?
      id = id.to_s
      @groups << { 'id' => id, 'label' => label } unless @groups.any? { |g| g['id'] == id }
    end

    def load_records
      raw_records = Aliases.pick(input, Aliases::TOP_RECORDS)
      raise InputError, 'input must contain a records list (records/原件)' if raw_records.nil?

      Array(raw_records).each_with_index do |raw, index|
        parse_record(raw, index, nil, false)
      end
    end

    def parse_record(raw, index, default_group, sealed)
      raise InputError, "record at index #{index} must be an object" unless raw.is_a?(Hash)

      id = Aliases.pick(raw, Aliases::RECORD_ID)
      raise InputError, "record at index #{index} is missing an id" if id.nil? || id.to_s.empty?
      id = id.to_s
      raise InputError, "duplicate record id: #{id}" if @records.key?(id)

      group_id = Aliases.pick(raw, Aliases::RECORD_GROUP) || default_group || "GROUP-#{id}"
      order_value = Aliases.pick(raw, Aliases::RECORD_ORDER)
      order = Aliases.integer_like?(order_value) ? Aliases.canonical_number(order_value) : index
      cost_value = Aliases.pick(raw, Aliases::RECORD_COST)
      cost = parse_cost(cost_value)
      approved_value = Aliases.pick(raw, Aliases::RECORD_APPROVED)
      approved = approved_value.nil? ? true : Aliases.truthy?(approved_value)
      fields = Aliases.pick(raw, Aliases::RECORD_FIELDS)
      fields = fields.is_a?(Hash) ? Aliases.stringify_keys(fields) : {}

      record = {
        'id' => id,
        'group' => group_id.to_s,
        'order' => order.is_a?(Integer) ? order : index,
        'seq' => index,
        'cost' => cost,
        'approved' => approved,
        'source' => Aliases.pick(raw, Aliases::RECORD_SOURCE),
        'type' => Aliases.pick(raw, Aliases::RECORD_TYPE),
        'bibkey' => Aliases.pick(raw, Aliases::RECORD_BIBKEY),
        'fields' => fields,
        'sealed' => sealed,
        'raw' => Aliases.stringify_keys(raw)
      }
      @records[id] = record
      @record_order << id
      add_group(record['group'], nil)
      record
    end

    def parse_cost(value)
      return 0 if value.nil?
      return value if value.is_a?(Numeric)

      text = value.to_s.strip.gsub(/[,，\s]/, '')
      cost =
        if text.match?(/\A[+-]?\d+\z/)
          text.to_i
        elsif text.match?(/\A[+-]?\d+(\.\d+)?\z/)
          text.to_f
        else
          raise InputError, "invalid retrieval cost: #{value.inspect}"
        end
      raise InputError, "retrieval cost must be non-negative: #{value.inspect}" if cost.negative?

      cost
    end

    def load_sealed_volumes
      volumes = Aliases.pick(input, Aliases::TOP_SEALED)
      Array(volumes).each_with_index do |volume, volume_index|
        volume = { 'id' => "SEALED-#{volume_index + 1}", 'groups' => [], 'records' => [] } if volume.is_a?(String)
        next unless volume.is_a?(Hash)

        volume_id = Aliases.pick(volume, %w[id volume_id batch 批次 卷号]) || "SEALED-#{volume_index + 1}"
        embedded = Aliases.pick(volume, %w[records originals 原件 记录]) || []
        Array(embedded).each_with_index do |raw, index|
          parse_record(raw, index, nil, true) unless raw.is_a?(Hash) && @records.key?(Aliases.pick(raw, Aliases::RECORD_ID)&.to_s)
        end

        frozen_ids = []
        sealed_locks = []
        groups_data = Aliases.pick(volume, %w[groups sealed_groups 登记组]) || []
        Array(groups_data).each do |group_data|
          next unless group_data.is_a?(Hash)

          group_id = Aliases.pick(group_data, Aliases::SEARCH_GROUP)&.to_s
          add_group(group_id, nil)
          selected = Aliases.pick(group_data, %w[selected_record_ids selected records record_ids 保留记录 留下的原件])
          selected_ids =
            case selected
            when Array then selected.map { |item| item.is_a?(Hash) ? Aliases.pick(item, Aliases::RECORD_ID) : item }
            when nil then []
            else [selected]
            end
          Array(Aliases.pick(group_data, %w[records 原件])).each do |raw|
            if raw.is_a?(Hash)
              rid = Aliases.pick(raw, Aliases::RECORD_ID)&.to_s
              parse_record(raw, 0, group_id, true) unless rid && @records.key?(rid)
              selected_ids << rid if rid
            end
          end
          locked = Aliases.pick(group_data, Aliases::LOCK_RECORD)
          selected_ids << locked if locked
          selected_ids.compact.map!(&:to_s)
          selected_ids.uniq!
          selected_ids.each do |rid|
            if @records.key?(rid)
              frozen_ids << rid
              @records[rid]['sealed'] = true
            end
          end
          if locked
            lock_id = Aliases.pick(group_data, Aliases::LOCK_ID) || "SEALED-LOCK-#{volume_id}-#{group_id}"
            sealed_locks << {
              'id' => lock_id.to_s,
              'machine_id' => Aliases.pick(group_data, Aliases::LOCK_MACHINE),
              'group_id' => group_id,
              'record_id' => locked.to_s,
              'search_id' => Aliases.pick(group_data, Aliases::LOCK_SEARCH),
              'suspended' => false,
              'sealed' => true
            }
          end
          @sealed_summary << {
            'volume_id' => volume_id.to_s,
            'group_id' => group_id,
            'record_ids' => selected_ids.reject { |rid| !@records.key?(rid) },
            'locked_record' => locked&.to_s
          }
        end

        @sealed_forced ||= Set.new
        @sealed_forced.merge(frozen_ids)
        @locks.concat(sealed_locks)
      end

      suspended = Aliases.pick(input, Aliases::TOP_SUSPENDED)
      collect_suspended(suspended)
      Array(@options['suspend'] || @options[:suspend]).each { |value| collect_suspended(value) }
    end

    def collect_suspended(value)
      case value
      when String then @suspended_ids.add(value)
      when Array then value.each { |item| collect_suspended(item) }
      when Hash
        id = Aliases.pick(value, Aliases::LOCK_ID)
        @suspended_ids.add(id.to_s) if id
      end
    end

    def load_machines_and_searches
      raw_machines = Aliases.pick(input, Aliases::TOP_MACHINES) || []
      default_query = Aliases.pick(input, Aliases::TOP_QUERY)

      Array(raw_machines).each_with_index do |raw, machine_index|
        raise InputError, "machine at index #{machine_index} must be an object" unless raw.is_a?(Hash)

        machine_id = Aliases.pick(raw, Aliases::MACHINE_ID) || "MACHINE-#{machine_index + 1}"
        machine_id = machine_id.to_s
        raise InputError, "duplicate machine id: #{machine_id}" if @machines.any? { |m| m['id'] == machine_id }

        machine = {
          'id' => machine_id,
          'label' => Aliases.pick(raw, Aliases::MACHINE_LABEL),
          'raw' => Aliases.stringify_keys(raw)
        }
        @machines << machine

        explicit_matches = normalize_id_list(Aliases.pick(raw, Aliases::MACHINE_MATCHES))
        raw_searches = Aliases.pick(raw, Aliases::MACHINE_SEARCHES)

        if raw_searches.is_a?(Array) && !raw_searches.empty?
          raw_searches.each_with_index do |search_raw, search_index|
            add_search(machine, search_raw, search_index, explicit_matches)
          end
        else
          conditions_source = Aliases.pick(raw, Aliases::MACHINE_QUERY) || default_query
          if explicit_matches && !explicit_matches.empty?
            group_ids = explicit_matches.map { |rid| @records.dig(rid, 'group') }.compact.uniq
            group_ids.each_with_index do |group_id, index|
              add_search(machine, {
                'id' => "#{machine_id}-#{group_id}",
                'group' => group_id,
                'fields' => conditions_source,
                'matches' => explicit_matches
              }, index, explicit_matches)
            end
          else
            @groups.each_with_index do |group, index|
              add_search(machine, {
                'id' => "#{machine_id}-#{group['id']}",
                'group' => group['id'],
                'fields' => conditions_source
              }, index, nil)
            end
          end
        end
      end
    end

    def add_search(machine, search_raw, index, machine_explicit)
      search_raw = {} unless search_raw.is_a?(Hash)
      search_id = Aliases.pick(search_raw, Aliases::SEARCH_ID) || "#{machine['id']}-Q#{index + 1}"
      group_id = Aliases.pick(search_raw, Aliases::SEARCH_GROUP)
      group_id = group_id.to_s if group_id
      conditions = parse_conditions(Aliases.pick(search_raw, Aliases::SEARCH_CONDITIONS))
      explicit = normalize_id_list(Aliases.pick(search_raw, Aliases::SEARCH_MATCHES)) || machine_explicit

      candidate_ids = @record_order.select do |rid|
        record = @records[rid]
        next false if group_id && record['group'] != group_id

        if explicit && !explicit.empty?
          explicit.include?(rid)
        else
          conditions.all? { |field, operator, expected| record_matches?(record, field, operator, expected) }
        end
      end

      @searches << {
        'id' => search_id.to_s,
        'machine_id' => machine['id'],
        'machine_label' => machine['label'],
        'group_id' => group_id,
        'conditions' => conditions.map { |f, op, e| [f, op, e] },
        'explicit_matches' => explicit || [],
        'candidate_ids' => candidate_ids
      }
    end

    def parse_conditions(source)
      return [] if source.nil?

      if source.is_a?(Array) &&
         source.all? { |condition| condition.is_a?(Array) && condition.size == 3 && condition[1].is_a?(String) }
        return source.map { |field, operator, expected| [field.to_s, operator.to_s, expected] }
      end

      entries =
        case source
        when Hash then source.to_a
        when Array then source.flat_map { |item| condition_entries(item) }
        when String then [source]
        else []
        end

      entries.filter_map do |entry|
        field, spec = entry.is_a?(Array) ? [entry[0], entry[1]] : [entry, true]
        next nil if field.nil?

        field = field.to_s
        if spec.is_a?(Hash)
          operator = Aliases.pick(spec, %w[op operator match matcher 算子 操作]) || 'eq'
          expected = Aliases.pick(spec, %w[value values expected arg operand 取值 值])
          expected = spec['values'] || spec[:values] if expected.nil? && spec.key?('values')
          [field, operator.to_s, expected]
        elsif spec == true
          [field, 'present', true]
        elsif spec.is_a?(Array)
          [field, 'in', spec]
        else
          [field, 'eq', spec]
        end
      end
    end

    def condition_entries(item)
      return [] if item.nil?
      if item.is_a?(Hash)
        field = Aliases.pick(item, %w[field name key 字段])
        return [] if field.nil?

        if item.key?('value') || item.key?(:value) || Aliases.pick(item, %w[operator op])
          [[field, Aliases.stringify_keys(item)]]
        else
          item.to_a
        end
      elsif item.is_a?(Array) && item.length == 2
        [item]
      else
        [[item, true]]
      end
    end

    def normalize_id_list(value)
      return nil if value.nil?
      Array(value).map do |item|
        item.is_a?(Hash) ? Aliases.pick(item, Aliases::RECORD_ID) : item
      end.compact.map(&:to_s)
    end

    def record_matches?(record, field, operator, expected)
      @matcher.match?(record_field_value(record, field), operator, expected)
    end

    def record_field_value(record, field)
      name = field.to_s
      return record['fields'][name] if record['fields'].key?(name)
      return record['raw'][name] if record['raw'].key?(name)

      Aliases::FIELD_ALIASES.each do |canonical, aliases|
        candidates = [canonical] + aliases
        return record['fields'][canonical] if record['fields'].key?(canonical)
        candidates.each do |alias_name|
          return record['fields'][alias_name] if record['fields'].key?(alias_name)
          return record['raw'][alias_name] if record['raw'].key?(alias_name)
        end
      end
      nil
    end

    def load_locks
      raw_locks = Aliases.pick(input, Aliases::TOP_LOCKS) || []
      Array(raw_locks).each_with_index do |raw, index|
        if raw.is_a?(String) || raw.is_a?(Integer)
          @locks << simple_lock(raw.to_s, index)
          next
        end
        next unless raw.is_a?(Hash)

        lock_id = Aliases.pick(raw, Aliases::LOCK_ID) || "LOCK-#{index + 1}"
        state = Aliases.pick(raw, Aliases::LOCK_STATE)
        suspended_flag = Aliases.truthy?(raw['suspended']) || Aliases.truthy?(raw[:suspended])
        suspended_by_state = state.is_a?(String) && %w[suspended hold pending 挂起 暂停].include?(state.strip.downcase)
        @locks << {
          'id' => lock_id.to_s,
          'machine_id' => Aliases.pick(raw, Aliases::LOCK_MACHINE)&.to_s,
          'group_id' => Aliases.pick(raw, Aliases::LOCK_GROUP)&.to_s,
          'record_id' => Aliases.pick(raw, Aliases::LOCK_RECORD)&.to_s,
          'search_id' => Aliases.pick(raw, Aliases::LOCK_SEARCH)&.to_s,
          'suspended' => suspended_flag || suspended_by_state || @suspended_ids.include?(lock_id.to_s),
          'sealed' => false,
          'raw' => Aliases.stringify_keys(raw)
        }
      end
    end

    def simple_lock(record_id, index)
      record = @records[record_id]
      {
        'id' => "LOCK-#{index + 1}",
        'machine_id' => nil,
        'group_id' => record ? record['group'] : nil,
        'record_id' => record_id,
        'search_id' => nil,
        'suspended' => @suspended_ids.include?("LOCK-#{index + 1}"),
        'sealed' => false
      }
    end

    def evaluate_locks
      @lock_evaluations = @locks.map { |lock| evaluate_lock(lock) }
    end

    def evaluate_lock(lock)
      evaluation = lock.dup
      evaluation['issues'] = []
      record = @records[lock['record_id']] if lock['record_id']

      if lock['record_id'].nil?
        evaluation['issues'] << { 'kind' => 'missing_record', 'message' => '签单没有指定原件' }
      elsif record.nil?
        evaluation['issues'] << { 'kind' => 'unknown_record',
                                  'message' => "签单指向仓中不存在的原件 #{lock['record_id']}" }
      elsif record['approved'] == false
        evaluation['issues'] << { 'kind' => 'record_unapproved',
                                  'message' => "签单原件 #{lock['record_id']} 未经审批，不能进入短本" }
      end

      target_search = lock['machine_id'] ? find_target_search(lock) : nil
      evaluation['search_id_resolved'] = target_search ? target_search['id'] : lock['search_id']
      evaluation['computed_first'] = nil
      evaluation['predecessor_ids'] = []

      if target_search
        candidates = target_search['candidate_ids']
        evaluation['computed_first'] = candidates.first
        if lock['record_id'] && candidates.include?(lock['record_id'])
          index = candidates.index(lock['record_id'])
          evaluation['predecessor_ids'] = candidates.first(index)
          unless candidates.first == lock['record_id']
            evaluation['issues'] << {
              'kind' => 'first_mismatch',
              'message' => "签认首条 #{lock['record_id']} 不是该检索的真实首条 #{candidates.first}",
              'computed_first' => candidates.first
            }
          end
        elsif lock['record_id'] && record
          evaluation['issues'] << {
            'kind' => 'lock_not_visible',
            'message' => "签单原件 #{lock['record_id']} 不满足 #{target_search['machine_id']} 的检索字段"
          }
        end
      elsif lock['group_id'] && record
        group_records = records_in_group_order(lock['group_id'])
        evaluation['computed_first'] = group_records.first
        if group_records.include?(lock['record_id'])
          index = group_records.index(lock['record_id'])
          evaluation['predecessor_ids'] = group_records.first(index)
          evaluation['issues'] << {
            'kind' => 'first_mismatch',
            'message' => "组内次序首条为 #{group_records.first}，签单锁定 #{lock['record_id']}"
          } unless group_records.first == lock['record_id']
        end
      elsif lock['machine_id'] && lock['group_id'].nil?
        evaluation['issues'] << { 'kind' => 'lock_scope_missing',
                                   'message' => "签单 #{lock['id']} 缺少登记组，无法定位检索" }
      end

      evaluation['hard_blocker'] = evaluation['issues'].any? { |issue| %w[unknown_record missing_record record_unapproved lock_not_visible lock_scope_missing].include?(issue['kind']) }
      evaluation
    end

    def find_target_search(lock)
      candidates = @searches.select do |search|
        (lock['machine_id'].nil? || search['machine_id'] == lock['machine_id']) &&
          (lock['group_id'].nil? || search['group_id'] == lock['group_id']) &&
          (lock['search_id'].nil? || search['id'] == lock['search_id'])
      end
      candidates.min_by { |search| search['id'] }
    end

    def records_in_group_order(group_id)
      @record_order
        .select { |rid| @records[rid]['group'] == group_id }
        .sort_by { |rid| [@records[rid]['order'], @records[rid]['seq']] }
    end

    def solve_edition
      @requirement_searches = @searches.select { |search| usable_candidate_ids(search).any? }
      @unfindable = @searches.reject { |search| search['candidate_ids'].any? }
      @unapproved_only = @searches.select do |search|
        search['candidate_ids'].any? && usable_candidate_ids(search).empty?
      end

      req_count = @requirement_searches.size
      cover_masks = {}
      @record_order.each do |rid|
        mask = 0
        @requirement_searches.each_with_index do |search, req_index|
          mask |= (1 << req_index) if usable_candidate_ids(search).include?(rid)
        end
        cover_masks[rid] = mask
      end
      costs = @records.transform_values { |record| record['cost'] }

      explicit_suspended = @lock_evaluations.select { |lock| lock['suspended'] }
      @suspended_lock_ids = explicit_suspended.map { |lock| lock['id'] }.to_set

      defective = @lock_evaluations.select { |lock| !lock['suspended'] && lock['hard_blocker'] }
      @blocker_entries = defective.map { |lock| blocker_from_lock(lock, 'invalid_signoff') }

      enforceable = @lock_evaluations.reject { |lock| lock['suspended'] || lock['hard_blocker'] }
      @diagnosed_blocking = []

      forced = (@sealed_forced || Set.new).to_a.dup
      forbidden = Set.new
      enforceable.each do |lock|
        forced << lock['record_id'] if lock['record_id']
        lock['predecessor_ids'].each { |rid| forbidden.add(rid) }
      end
      forced.uniq!

      solution = run_cover(req_count, cover_masks, costs, forced, forbidden)

      unless solution
        remaining = enforceable.dup
        loop do
          candidates = remaining.reject { |lock| lock['sealed'] }
          culprit = find_removal_culprit(remaining, candidates, req_count, cover_masks, costs)
          break if culprit.nil?

          @diagnosed_blocking << culprit
          remaining.delete(culprit)
          @blocker_entries << blocker_from_lock(culprit, 'joint_delivery_conflict',
                                                conflict_detail(culprit, remaining, forbidden))
          solution = run_cover(req_count, cover_masks, costs, constraints_for(remaining).first,
                               constraints_for(remaining).last)
          break if solution
        end
        @enforced_locks = remaining
      else
        @enforced_locks = enforceable
      end

      if solution.nil?
        solution = run_cover(req_count, cover_masks, costs,
                             (@sealed_forced || Set.new).to_a, Set.new)
        @fallback_coverage_only = true
      else
        @fallback_coverage_only = false
      end

      @solution = solution
      @final_forced = forced
      @final_forbidden = forbidden
      @cover_masks = cover_masks
      @costs = costs
    end

    def constraints_for(locks)
      forced = (@sealed_forced || Set.new).to_a.dup
      forbidden = Set.new
      locks.each do |lock|
        forced << lock['record_id'] if lock['record_id']
        lock['predecessor_ids'].each { |rid| forbidden.add(rid) }
      end
      [forced.uniq, forbidden]
    end

    def run_cover(req_count, cover_masks, costs, forced, forbidden)
      ExactCover.solve(req_count, @record_order, cover_masks, costs, forced, forbidden,
                       node_limit: @node_limit)
    end

    def find_removal_culprit(remaining, candidates, req_count, cover_masks, costs)
      candidates.each do |lock|
        forced, forbidden = constraints_for(remaining - [lock])
        return lock if run_cover(req_count, cover_masks, costs, forced, forbidden)
      end
      conflicts = contradiction_map(remaining)
      candidates.max_by { |lock| conflicts[lock['id']]&.size || 0 }
    end

    def contradiction_map(locks)
      forced, forbidden = constraints_for(locks)
      map = locks.to_h { |lock| [lock['id'], []] }
      forced.each do |rid|
        next unless forbidden.include?(rid)

        locks.each do |lock|
          if lock['predecessor_ids'].include?(rid)
            map[lock['id']] << { 'kind' => 'forced_record_excluded', 'record_id' => rid }
          end
        end
      end
      @requirement_searches.each_with_index do |search, req_index|
        candidates = usable_candidate_ids(search).reject { |rid| forbidden.include?(rid) }
        next unless candidates.empty?

        locks.each do |lock|
          if lock['predecessor_ids'].intersect?(usable_candidate_ids(search))
            map[lock['id']] << { 'kind' => 'coverage_wiped', 'machine_id' => search['machine_id'],
                                 'group_id' => search['group_id'], 'search_id' => search['id'] }
          end
        end
      end
      map
    end

    def conflict_detail(lock, remaining_locks, _forbidden)
      details = []
      lock['predecessor_ids'].each do |rid|
        other = remaining_locks.find { |other_lock| other_lock['record_id'] == rid }
        if other
          details << "排除签单 #{lock['id']} 的首条前置记录 #{rid}，但它是签单 #{other['id']} 锁定的首条"
        end
        search = @requirement_searches.find do |search|
          usable_candidate_ids(search).size == 1 && usable_candidate_ids(search).first == rid
        end
        if search
          details << "前置记录 #{rid} 是 #{search['machine_id']}/#{search['group_id']} 的唯一可查原件"
        end
      end
      details
    end

    def blocker_from_lock(lock, kind, details = [])
      {
        'lock_id' => lock['id'],
        'kind' => kind,
        'machine_id' => lock['machine_id'],
        'group_id' => lock['group_id'],
        'record_id' => lock['record_id'],
        'message' => blocker_message(lock, kind),
        'details' => details + Array(lock['issues']).map { |issue| issue['message'] },
        'recommended_action' => 'suspend_signoff'
      }
    end

    def blocker_message(lock, kind)
      case kind
      when 'invalid_signoff'
        "签单 #{lock['id']} 无法作为共同出件约束：#{Array(lock['issues']).map { |i| i['message'] }.join('；')}"
      when 'joint_delivery_conflict'
        "签单 #{lock['id']} 的首条保全会排斥其他机器的唯一结果或另一张签单，阻碍共同出件"
      else
        "签单 #{lock['id']} 阻碍共同出件"
      end
    end

    def usable_candidate_ids(search)
      search['candidate_ids'].select { |rid| @records[rid]['approved'] }
    end

    def build_report
      selected_ids = @solution ? @solution.selected : []
      selected_set = selected_ids.to_set
      ordered_selected = order_records(selected_ids)

      verification = @searches.map do |search|
        edition_hits = search['candidate_ids'].select { |rid| selected_set.include?(rid) }
        lock = lock_for_search(search)
        hits_for_state = lock && lock['machine_id'] ? edition_hits : nil
        lock_state = state_of_lock(lock, selected_set, hits_for_state) if lock
        {
          'search_id' => search['id'],
          'machine_id' => search['machine_id'],
          'machine_label' => search['machine_label'],
          'group_id' => search['group_id'],
          'reachable' => search['candidate_ids'].any?,
          'original_first' => search['candidate_ids'].first,
          'original_hits' => search['candidate_ids'],
          'edition_hits' => edition_hits,
          'edition_first' => edition_hits.first,
          'found' => edition_hits.any?,
          'locked_record' => lock ? lock['record_id'] : nil,
          'lock_id' => lock ? lock['id'] : nil,
          'lock_state' => lock_state
        }
      end

      unfindable_report = @unfindable.map do |search|
        {
          'search_id' => search['id'],
          'machine_id' => search['machine_id'],
          'group_id' => search['group_id'],
          'reason' => 'no_matching_original_record',
          'message' => "查阅台 #{search['machine_id']} 在登记组 #{search['group_id']} 下按检索字段查不到任何原件"
        }
      end
      @unapproved_only.each do |search|
        unfindable_report << {
          'search_id' => search['id'],
          'machine_id' => search['machine_id'],
          'group_id' => search['group_id'],
          'reason' => 'no_approved_record',
          'message' => "查阅台 #{search['machine_id']} 在登记组 #{search['group_id']} 下的命中原件均未审批"
        }
      end

      locks_report = @lock_evaluations.map { |lock| lock_report(lock, selected_set) }

      edition_records = ordered_selected.map { |rid| public_record(@records[rid]) }
      cost_items = ordered_selected.map { |rid| { 'record_id' => rid, 'cost' => @costs[rid] } }
      total_cost = ordered_selected.sum { |rid| @costs[rid] }

      @report = {
        'status' => @blocker_entries.empty? && @unapproved_only.empty? ? 'complete' : 'blocked',
        'instance_summary' => {
          'machine_count' => @machines.size,
          'record_count' => @records.size,
          'group_count' => @groups.size,
          'search_count' => @searches.size,
          'reachable_search_count' => @requirement_searches.size,
          'active_lock_count' => @lock_evaluations.count { |l| !l['suspended'] && !l['hard_blocker'] },
          'suspended_lock_count' => @lock_evaluations.count { |l| l['suspended'] },
          'blocking_lock_count' => @blocker_entries.size
        },
        'edition' => {
          'record_ids' => ordered_selected,
          'records' => edition_records,
          'cost_items' => cost_items,
          'total_cost' => total_cost,
          'record_count' => ordered_selected.size,
          'bibtex' => Bibtex.render(edition_records)
        },
        'verification' => verification,
        'unfindable_groups' => unfindable_report,
        'locks' => locks_report,
        'blockers' => @blocker_entries,
        'optimization' => @solution ? {
          'method' => 'exact_weighted_set_cover_branch_and_bound',
          'exact' => @solution.exact,
          'nodes_explored' => @solution.nodes,
          'optimal_cost' => total_cost,
          'solver_lower_bound_at_root' => @solution.lower_bound
        } : { 'method' => 'unresolved', 'exact' => false },
        'batch' => {
          'sealed_volumes_preserved' => @sealed_summary,
          'sealed_record_ids' => (@sealed_forced || Set.new).to_a.sort,
          'incremental' => !@sealed_summary.empty?
        }
      }
    end

    def order_records(ids)
      ids.uniq.sort_by do |rid|
        record = @records[rid]
        group_index = @groups.index { |g| g['id'] == record['group'] } || 9_999
        [group_index, record['order'], record['seq']]
      end
    end

    def lock_for_search(search)
      @lock_evaluations.find do |lock|
        (lock['machine_id'].nil? || lock['machine_id'] == search['machine_id']) &&
          (lock['group_id'].nil? || lock['group_id'] == search['group_id']) &&
          (lock['search_id'].nil? || lock['search_id'] == search['id']) &&
          !lock['suspended']
      end
    end

    def state_of_lock(lock, selected_set, edition_hits = nil)
      return 'suspended' if lock['suspended']
      return 'blocked' if lock['hard_blocker'] || @diagnosed_blocking.include?(lock)

      locked_record = lock['record_id']
      return 'not_honored' unless locked_record && selected_set.include?(locked_record)

      first_hit = edition_hits&.first
      if first_hit.nil?
        target = @searches.find { |search| search['id'] == lock['search_id_resolved'] }
        if target
          hits = target['candidate_ids'].select { |rid| selected_set.include?(rid) }
          first_hit = hits.first
        elsif lock['group_id']
          group_hits = records_in_group_order(lock['group_id']).select { |rid| selected_set.include?(rid) }
          first_hit = group_hits.first
        end
      end
      return 'satisfied' if first_hit == locked_record

      'retained_not_first'
    end

    def lock_report(lock, selected_set)
      state = state_of_lock(lock, selected_set)
      {
        'id' => lock['id'],
        'machine_id' => lock['machine_id'],
        'group_id' => lock['group_id'],
        'search_id' => lock['search_id_resolved'],
        'record_id' => lock['record_id'],
        'state' => state,
        'sealed' => lock['sealed'] == true,
        'computed_first' => lock['computed_first'],
        'predecessor_ids' => lock['predecessor_ids'],
        'issues' => lock['issues']
      }
    end

    def public_record(record)
      {
        'id' => record['id'],
        'group' => record['group'],
        'order' => record['order'],
        'cost' => record['cost'],
        'approved' => record['approved'],
        'source' => record['source'],
        'type' => record['type'],
        'bibkey' => record['bibkey'],
        'fields' => record['fields'].merge(
          record['raw'].slice(*%w[title author editor volume year publisher address edition pages isbn series number month note])
        ).compact
      }
    end

    def result
      @report
    end
  end

  class Bibtex
    FIELD_ORDER = %w[title author editor volume number year month series publisher
                      address edition pages isbn doi url note source].freeze

    def self.render(records)
      records.map { |record| render_entry(record) }.join("\n\n") + "\n"
    end

    def self.render_entry(record)
      key = record['bibkey'] || sanitize_key(record['id'])
      type = (record['type'] || 'book').to_s.downcase
      type = 'book' unless type =~ /\A[a-z]+\z/
      fields = collect_fields(record)
      lines = fields.each_with_index.map do |(name, value), index|
        suffix = index == fields.size - 1 ? '' : ','
        "  #{name} = {#{escape(value)}}#{suffix}"
      end
      "@#{type}{#{key},\n#{lines.join("\n")}\n}"
    end

    def self.collect_fields(record)
      merged = {}
      (record['fields'] || {}).each do |key, value|
        merged[key.to_s] = value unless value.nil? || value.to_s.strip.empty?
      end
      %w[title author editor volume number year month series publisher address
         edition pages isbn doi url note source].each do |name|
        value = record[name]
        next if value.nil? || value.to_s.strip.empty?
        merged[name] ||= value
      end
      ordered = FIELD_ORDER.select { |name| merged.key?(name) }
      extras = merged.keys.reject { |name| FIELD_ORDER.include?(name) }.sort
      (ordered + extras).map { |name| [name, format_value(merged[name])] }
    end

    def self.format_value(value)
      case value
      when Array then value.map { |item| format_value(item) }.join(' and ')
      else value.to_s
      end
    end

    def self.escape(value)
      value.to_s.gsub(/[\\{}%#&_]/) { |character| '\\' + character }
    end

    def self.sanitize_key(id)
      key = id.to_s.gsub(/[^A-Za-z0-9_:.-]/, '_')
      key = "record_#{key}" unless key =~ /\A[A-Za-z]/
      key
    end
  end

  class Solver
    def initialize(input, options = {})
      @planner = Planner.new(input, options)
    end

    def solve
      @planner.plan
    end
  end

  def self.solve(input, options = {})
    Planner.new(input, options).plan
  end

  def self.solve!(input, options = {})
    report = solve(input, options)
    raise BlockedEdition, report if report['status'] == 'blocked'

    report
  end

  def self.solve_json(json_text, options = {})
    input = JSON.parse(json_text)
    solve(input, options)
  rescue JSON::ParserError => e
    raise InputError, "invalid JSON input: #{e.message}"
  end

  def self.cli(argv)
    options = { suspend: [] }
    out_path = nil
    bibtex_path = nil
    strict = false
    parser = OptionParser.new do |opts|
      opts.banner = "Usage: short-bibliography [options] [input.json] [output.json]"
      opts.on('--out PATH', 'Write full JSON report to PATH (default: stdout; second positional also accepted)') do |path|
        out_path = path
      end
      opts.on('--bibtex PATH', 'Write the openable BibTeX short edition to PATH') { |path| bibtex_path = path }
      opts.on('--suspend IDS', 'Comma-separated lock ids to suspend') do |ids|
        options[:suspend].concat(ids.split(',').map(&:strip).reject(&:empty?))
      end
      opts.on('--strict', 'Exit with status 2 when blocking sign-offs remain') { strict = true }
      opts.on('-h', '--help', 'Show this help') { puts opts; return 0 }
    end

    positional = parser.parse!(argv)
    input_path = positional[0]
    out_path ||= positional[1]
    json_text =
      if input_path && input_path != '-'
        File.read(input_path)
      else
        $stdin.read
      end

    input = JSON.parse(json_text)
    if options[:suspend].any?
      existing = input['suspended_locks'] || input[:suspended_locks] || []
      input['suspended_locks'] = Array(existing) + options[:suspend]
    end

    report = solve(input)
    json_output = JSON.pretty_generate(report)
    if out_path
      File.write(out_path, json_output + "\n")
    else
      $stdout.puts(json_output)
    end
    if bibtex_path
      File.write(bibtex_path, report['edition']['bibtex'])
    end
    if strict && report['status'] == 'blocked'
      warn "short-bibliography: #{report['blockers'].size} blocking sign-off(s); see blockers in report"
      return 2
    end
    0
  rescue InputError, JSON::ParserError => e
    warn "short-bibliography: #{e.message}"
    return 1
  rescue SystemCallError => e
    warn "short-bibliography: #{e.message}"
    return 1
  end
end
