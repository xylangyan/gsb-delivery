# frozen_string_literal: true

require "kafka/digest"

module Kafka
  # Offline send pre-flight checks for partition expansion / cut-over batches.
  #
  # A batch is described as a set of send points. Every record in a point shares
  # one approved partition key option; an option either keeps each record's
  # original message key or pins every record to a fixed byte key from the
  # approved {Registry}. Signed points are locked to their already-filed option
  # and may not change key.
  #
  # The planner works against several target layouts at once (e.g. 2, 3 and 4
  # partitions during expansion and cut-back) and returns the lowest-fee plan
  # that fits every layout, honoring per-partition total capacities as well as
  # per-partition/per-receive-category quotas. Batch-approved key packages are
  # all-or-nothing.
  #
  # Routing always uses the library default partitioner digest (CRC32), exactly
  # as {Kafka::Partitioner} does by default. Nothing here talks to Kafka.
  module DispatchPreflight
    class Error < Kafka::Error
    end

    # Raised when the batch description itself is invalid, before any planning.
    class InvalidInput < Error
    end

    # Raised if the exact search cannot finish within the configured node budget.
    class SearchLimitExceeded < Error
    end

    # The shared, approved registry of partition byte keys.
    #
    # Registration order is the approval sequence used to break fee ties.
    # Every registered value must be a non-nil String; the empty string is
    # a valid key.
    class Registry
      attr_reader :entries

      def initialize(keys = [])
        @entries = []
        @index = {}
        keys.each { |key| register(key) }
      end

      # Registers a key and returns its approval sequence index.
      def register(key)
        Registry.validate_key!(key)
        @index[key] ||= begin
          @entries << key
          @entries.size - 1
        end
      end

      def index_for(key)
        @index.fetch(key) do
          raise InvalidInput, "partition key #{key.inspect} is not in the approved registry"
        end
      end

      def include?(key)
        @index.key?(key)
      end

      def self.validate_key!(key)
        raise InvalidInput, "partition key must be a non-nil String" unless key.is_a?(String)
      end
    end

    # One original record of the batch.
    #
    # @attr key [String] the original message key, never nil (empty allowed).
    # @attr category [Symbol, String] the receive category it consumes quota from.
    # @attr value [Object] optional payload reference kept for line-by-line
    #   reconciliation; it never affects routing.
    class Record
      attr_reader :key, :category, :value

      def initialize(key:, category:, value: nil)
        Registry.validate_key!(key)
        @key = key
        @category = category
        @value = value
      end
    end

    # One target topology (e.g. the 2-partition, 3-partition or cut-back
    # 4-partition layout).
    #
    # Capacities describe remaining headroom after receipts already filed:
    # +totals+ maps partition ids to +capacity+/+occupied+ pairs and
    # +categories+ maps +[partition, category]+ pairs the same way. A
    # partition with zero total capacity simply accepts nothing.
    class Layout
      attr_reader :name, :partition_count, :totals, :categories

      def initialize(name:, partition_count:, totals:, categories: {})
        unless partition_count.is_a?(Integer) && partition_count > 0
          raise InvalidInput, "layout #{name.inspect} needs at least one partition"
        end

        @name = name
        @partition_count = partition_count
        @totals = normalize_cells(totals, partition_count, "total capacity")
        @categories = normalize_category_cells(categories, partition_count)
      end

      def total_headroom(partition)
        cell = @totals[partition]
        cell ? cell[:capacity] - cell[:occupied] : 0
      end

      def category_headroom(partition, category)
        cell = @categories[[partition, category]]
        cell ? cell[:capacity] - cell[:occupied] : nil
      end

      private

      def normalize_cells(cells, partition_count, label)
        cells.each_with_object({}) do |(partition, cell), normalized|
          validate_partition!(partition, partition_count)
          capacity = cell.fetch(:capacity)
          occupied = cell.fetch(:occupied, 0)
          validate_counts!(label, capacity, occupied)
          normalized[partition] = { capacity: capacity, occupied: occupied }
        end
      end

      def normalize_category_cells(cells, partition_count)
        cells.each_with_object({}) do |((partition, category), cell), normalized|
          validate_partition!(partition, partition_count)
          capacity = cell.fetch(:capacity)
          occupied = cell.fetch(:occupied, 0)
          validate_counts!("category #{category.inspect} quota", capacity, occupied)
          normalized[[partition, category]] = { capacity: capacity, occupied: occupied }
        end
      end

      def validate_partition!(partition, partition_count)
        return if partition.is_a?(Integer) && partition >= 0 && partition < partition_count

        raise InvalidInput, "layout #{name.inspect} references partition #{partition.inspect} outside 0...#{partition_count - 1}"
      end

      def validate_counts!(label, capacity, occupied)
        raise InvalidInput, "layout #{name.inspect} has a negative #{label}" if capacity < 0 || occupied < 0
        raise InvalidInput, "layout #{name.inspect} #{label} is over-occupied" if occupied > capacity
      end
    end

    # One approved choice for a send point.
    #
    # +kind+ is either +:original_key+ (each record keeps its own message key)
    # or +:fixed+ (every record is pinned to +key+).
    class KeyOption
      attr_reader :id, :kind, :key, :fee, :approval_index

      def self.original(id:, fee:, approval_index:)
        new(id: id, kind: :original_key, key: nil, fee: fee, approval_index: approval_index)
      end

      def self.fixed(id:, key:, fee:, approval_index:)
        Registry.validate_key!(key)
        new(id: id, kind: :fixed, key: key, fee: fee, approval_index: approval_index)
      end

      def initialize(id:, kind:, key:, fee:, approval_index:)
        raise InvalidInput, "unknown option kind #{kind.inspect}" unless [:original_key, :fixed].include?(kind)
        raise InvalidInput, "option fee cannot be negative" if fee < 0

        @id = id
        @kind = kind
        @key = key
        @fee = fee
        @approval_index = approval_index
      end

      def fixed?
        kind == :fixed
      end

      def effective_key(record_key)
        fixed? ? key : record_key
      end
    end

    # A send point: its records and the options it is allowed to pick from.
    # A signed point must carry exactly one locked option and cannot re-key.
    class SendPoint
      attr_reader :id, :records, :options, :signed

      def initialize(id:, records:, options:, signed: false)
        raise InvalidInput, "send point #{id.inspect} has no records" if records.empty?
        raise InvalidInput, "send point #{id.inspect} has no options" if options.empty?

        if signed && options.size != 1
          raise InvalidInput, "signed send point #{id.inspect} is locked to its filed option"
        end

        @id = id
        @records = records
        @options = options
        @signed = signed
      end

      def signed?
        @signed
      end
    end

    # A batch-approved key package: every member point must take its package
    # option together, or the whole package is dropped.
    class KeyPackage
      attr_reader :id, :members

      # @param members [Hash{Object => Object}] point id => package option id.
      def initialize(id:, members:)
        raise InvalidInput, "package #{id.inspect} needs at least one member" if members.empty?

        @id = id
        @members = members
      end
    end

    # The planning outcome.
    class PlanResult
      attr_reader :feasible, :total_fee, :selections, :layout_reports,
                    :record_routes, :blockers, :search_nodes

      def initialize(feasible:, total_fee: nil, selections: {}, layout_reports: [],
                     record_routes: [], blockers: [], search_nodes: 0)
        @feasible = feasible
        @total_fee = total_fee
        @selections = selections
        @layout_reports = layout_reports
        @record_routes = record_routes
        @blockers = blockers
        @search_nodes = search_nodes
      end

      def feasible?
        feasible
      end

      def to_h
        hash = {
          feasible: feasible,
          total_fee: total_fee,
          selections: selections,
          layout_reports: layout_reports,
          record_routes: record_routes,
          search_nodes: search_nodes
        }
        hash[:blockers] = blockers unless feasible
        hash
      end
    end

    # Finds the cheapest option assignment that fits every layout.
    #
    # Feasibility only depends on each key's CRC32 partition signature per
    # layout, so records sharing a signature are aggregated and original byte
    # combinations are never enumerated. The remaining capacity of every quota
    # cell is a fixed-position vector consumed by an exact, memoized
    # depth-first search with package all-or-nothing branches.
    class Planner
      # Hard safety valve; typical ~100-point batches stay well below it thanks
      # to signature aggregation and memoized search.
      DEFAULT_NODE_BUDGET = 500_000

      def initialize(layouts:, points:, packages: [], registry: nil, node_budget: DEFAULT_NODE_BUDGET)
        @layouts = layouts
        @points = points
        @packages = packages
        @registry = registry
        @node_budget = node_budget
        @digest = Digest.find_digest(:crc32)
        @nodes = 0
        @memo = {}
        @best_fee = nil

        validate!
        build_positions!
        build_cells!
        build_signatures!
        build_option_loads!
        build_suffix_min_fees!
      end

      def call
        result = solve(0, @initial_remaining.dup, 0, 0, 0)

        if result.nil?
          PlanResult.new(feasible: false, blockers: build_blockers, search_nodes: @nodes)
        else
          build_feasible_result(result)
        end
      end

      private

      def validate!
        raise InvalidInput, "at least one layout is required" if @layouts.empty?
        raise InvalidInput, "at least one send point is required" if @points.empty?

        layout_names = @layouts.map(&:name)
        raise InvalidInput, "layout names must be unique" if layout_names.uniq.size != layout_names.size

        point_ids = @points.map(&:id)
        raise InvalidInput, "send point ids must be unique" if point_ids.uniq.size != point_ids.size

        @point_by_id = @points.each_with_object({}) { |point, map| map[point.id] = point }
        validate_options!
        validate_packages!
      end

      def validate_options!
        @points.each do |point|
          option_ids = point.options.map(&:id)
          raise InvalidInput, "point #{point.id.inspect} has duplicate option ids" if option_ids.uniq.size != option_ids.size

          point.options.each do |option|
            next unless option.fixed?

            if @registry.nil? || !@registry.include?(option.key)
              raise InvalidInput, "point #{point.id.inspect} option #{option.id.inspect} uses unregistered key #{option.key.inspect}"
            end
          end
        end
      end

      def validate_packages!
        @point_packages = {}

        @packages.each do |package|
          package.members.each do |point_id, option_id|
            point = @point_by_id.fetch(point_id) do
              raise InvalidInput, "package #{package.id.inspect} references unknown point #{point_id.inspect}"
            end

            unless point.options.any? { |option| option.id == option_id }
              raise InvalidInput, "package #{package.id.inspect} references unknown option #{option_id.inspect} on point #{point_id.inspect}"
            end

            if @point_packages.key?(point_id)
              raise InvalidInput, "point #{point_id.inspect} belongs to more than one package"
            end

            @point_packages[point_id] = package
          end
        end
      end

      def build_positions!
        @positions = {}
        @points.each_with_index { |point, index| @positions[point.id] = index }
      end

      # Flattens every quota cell (per-layout total cells first, then category
      # cells) into a fixed-position remaining-capacity vector.
      def build_cells!
        @cell_index = {}
        @cell_descriptors = []

        @layouts.each do |layout|
          (0...layout.partition_count).each do |partition|
            register_cell(layout.name, partition, nil)
            layout.categories.each_key do |(cell_partition, category)|
              register_cell(layout.name, cell_partition, category) if cell_partition == partition
            end
          end
        end

        @initial_remaining = @cell_descriptors.map do |layout_name, partition, category|
          layout = @layouts.find { |candidate| candidate.name == layout_name }
          if category.nil?
            layout.total_headroom(partition)
          else
            layout.category_headroom(partition, category)
          end
        end
      end

      def register_cell(layout_name, partition, category)
        key = [layout_name, partition, category]
        return if @cell_index.key?(key)

        @cell_index[key] = @cell_descriptors.size
        @cell_descriptors << key
      end

      # CRC32 signatures are cached once per distinct key. Record combinations
      # are never enumerated: routing only depends on the signature tuple.
      def build_signatures!
        @signatures = {}

        distinct_keys.each do |key|
          @signatures[key] = @layouts.each_with_object({}) do |layout, map|
            map[layout.name] = @digest.hash(key) % layout.partition_count
          end
        end
      end

      def distinct_keys
        keys = {}
        @points.each do |point|
          point.records.each { |record| keys[record.key] = true }
          point.options.each do |option|
            keys[option.key] = true if option.fixed?
          end
        end
        keys.keys
      end

      def build_option_loads!
        @option_loads = {}

        @points.each do |point|
          @option_loads[point.id] = point.options.each_with_object({}) do |option, map|
            map[option.id] = [option, sparse_loads(loads_for(point, option))]
          end
        end
      end

      # Per-position minimum option fee and fee-ordered options. The suffix
      # sums are admissible lower bounds even when a package rejection later
      # forbids an option, because they can only underestimate the real cost.
      def build_suffix_min_fees!
        @ordered_options = {}
        position_min_fee = @points.map do |point|
          @ordered_options[point.id] = point.options.sort_by do |option|
            [option.fee, option.approval_index]
          end
          point.options.map(&:fee).min
        end

        @suffix_min_fee = Array.new(@points.size + 1, 0)
        (@points.size - 1).downto(0) do |index|
          @suffix_min_fee[index] = @suffix_min_fee[index + 1] + position_min_fee.fetch(index)
        end
      end

      def loads_for(point, option)
        loads = blank_loads

        point.records.each do |record|
          effective_key = option.effective_key(record.key)

          @layouts.each do |layout|
            partition = @signatures.fetch(effective_key).fetch(layout.name)
            bucket = loads[layout.name][partition]
            bucket[:total] += 1
            bucket[:categories][record.category] = bucket[:categories].fetch(record.category, 0) + 1
          end
        end

        loads
      end

      def blank_loads
        @layouts.each_with_object({}) do |layout, map|
          map[layout.name] = Hash.new { |partitions, partition| partitions[partition] = { total: 0, categories: {} } }
        end
      end

      def sparse_loads(loads)
        sparse = { cells: {}, impossible: false, missing: {} }

        loads.each do |layout_name, partitions|
          partitions.each do |partition, bucket|
            add_sparse(sparse, [layout_name, partition, nil], bucket[:total])
            bucket[:categories].each do |category, count|
              add_sparse(sparse, [layout_name, partition, category], count)
            end
          end
        end

        sparse
      end

      # An undeclared [partition, category] quota cell means that category
      # cannot be received there at all, i.e. it has zero quota.
      def add_sparse(sparse, cell, count)
        index = @cell_index[cell]
        if index.nil?
          sparse[:impossible] = true
          sparse[:missing][cell] = sparse[:missing].fetch(cell, 0) + count
        else
          sparse[:cells][index] = sparse[:cells].fetch(index, 0) + count
        end
      end

      # Exact depth-first branch and bound. The state is the point position,
      # the remaining capacity vector, the adopted/rejected package bitmasks
      # and the fee accumulated by earlier points. Memoization keeps the
      # cheapest suffix for an identical state while suffix minimum fees give
      # an admissible lower bound, so original key-byte combinations are never
      # enumerated.
      def solve(position, remaining, adopted, rejected, spent)
        return empty_solution if position == @points.size

        # Equal-fee branches must survive so the approval-sequence tie break
        # can pick the lexicographically smallest plan.
        if @best_fee && spent + @suffix_min_fee.fetch(position) > @best_fee
          return nil
        end

        memo_key = [position, remaining, adopted, rejected, spent]
        memoized = @memo[memo_key]
        return nil if memoized == :unavailable

        if memoized
          return memoized if @best_fee.nil? || spent + memoized.fetch(:fee) <= @best_fee

          return nil
        end

        @nodes += 1
        if @nodes > @node_budget
          raise SearchLimitExceeded, "pre-flight search exceeded #{@node_budget} nodes"
        end

        point = @points[position]
        package = @point_packages[point.id]
        best =
          if package.nil?
            best_branches(point, remaining, adopted, rejected, spent)
          elsif package_leader?(package, point)
            package_leader_branches(point, package, remaining, adopted, rejected, spent)
          elsif adopted?(adopted, package)
            forced_package_branch(point, package, remaining, adopted, rejected, spent)
          else
            # The leader is always visited first and decides adopt or reject;
            # reaching a member without the adopted bit means the package was
            # rejected, so its package option is forbidden.
            best_branches(point, remaining, adopted, rejected, spent,
                          forbidden_option_id: package.members.fetch(point.id))
          end

        if best.nil?
          @memo[memo_key] = :unavailable
        else
          @memo[memo_key] = best
          total_fee = spent + best.fetch(:fee)
          @best_fee = total_fee if @best_fee.nil? || total_fee < @best_fee
        end

        best
      end

      def empty_solution
        { fee: 0, approvals: {}, choices: {} }
      end

      def package_leader?(package, point)
        leader_id = package.members.keys.min_by { |point_id| @positions.fetch(point_id) }
        leader_id == point.id
      end

      def package_leader_branches(leader, package, remaining, adopted, rejected, spent)
        bit = package_bit(package)
        branches = []

        # Reject the whole package: every member loses its package option.
        rejected_solution = best_branches(
          leader, remaining, adopted, rejected | bit, spent,
          forbidden_option_id: package.members.fetch(leader.id)
        )
        branches << rejected_solution if rejected_solution

        # Adopt the whole package: all member loads must fit together and are
        # applied up front; each member fee is counted when that member point
        # is reached, including the leader's fee here at its own position.
        combined = combined_package_load(package)
        if fits?(remaining, combined)
          leader_option = option_for(leader.id, package.members.fetch(leader.id))
          next_spent = spent + leader_option.fee
          next_position = @positions.fetch(leader.id) + 1

          unless @best_fee && next_spent + @suffix_min_fee.fetch(next_position) > @best_fee
            suffix = solve(
              next_position,
              apply_load(remaining, combined),
              adopted | bit, rejected, next_spent
            )
            branches << merge_solution(suffix, leader_option.fee, leader, leader_option) if suffix
          end
        end

        branches.min_by { |solution| rank(solution) }
      end

      def forced_package_branch(point, package, remaining, adopted, rejected, spent)
        option = option_for(point.id, package.members.fetch(point.id))
        next_spent = spent + option.fee
        next_position = @positions.fetch(point.id) + 1
        return nil if @best_fee && next_spent + @suffix_min_fee.fetch(next_position) > @best_fee

        suffix = solve(next_position, remaining, adopted, rejected, next_spent)
        return nil unless suffix

        merge_solution(suffix, option.fee, point, option)
      end

      def best_branches(point, remaining, adopted, rejected, spent, forbidden_option_id: nil)
        best = nil
        next_position = @positions.fetch(point.id) + 1

        ordered_options(point).each do |option|
          next if option.id == forbidden_option_id

          candidate, loads = @option_loads.fetch(point.id).fetch(option.id)
          next unless fits?(remaining, loads)

          next_spent = spent + candidate.fee
          next if @best_fee && next_spent + @suffix_min_fee.fetch(next_position) > @best_fee

          suffix = solve(next_position, apply_load(remaining, loads), adopted, rejected, next_spent)
          next unless suffix

          solution = merge_solution(suffix, candidate.fee, point, candidate)
          best = solution if best.nil? || (rank(solution) <=> rank(best)) == -1
        end

        best
      end

      def combined_package_load(package)
        combined = { cells: {}, impossible: false, missing: {} }

        package.members.each do |point_id, option_id|
          loads = @option_loads.fetch(point_id).fetch(option_id).last
          combined[:impossible] = true if loads[:impossible]
          loads[:missing].each { |cell, count| combined[:missing][cell] = combined[:missing].fetch(cell, 0) + count }
          loads[:cells].each { |index, count| combined[:cells][index] = combined[:cells].fetch(index, 0) + count }
        end

        combined
      end

      def merge_solution(suffix, fee, point, option)
        {
          fee: fee + suffix.fetch(:fee),
          approvals: suffix.fetch(:approvals).merge(@positions.fetch(point.id) => option.approval_index),
          choices: suffix.fetch(:choices).merge(point.id => option)
        }
      end

      # Fee first; equal-fee plans are ordered by the approval sequence of
      # their chosen options, point by point.
      def rank(solution)
        [solution.fetch(:fee), solution.fetch(:approvals).sort]
      end

      def ordered_options(point)
        @ordered_options.fetch(point.id)
      end

      def adopted?(adopted, package)
        (adopted & package_bit(package)) != 0
      end

      def package_bit(package)
        1 << @packages.index(package)
      end

      def option_for(point_id, option_id)
        @option_loads.fetch(point_id).fetch(option_id).first
      end

      def fits?(remaining, loads)
        return false if loads[:impossible]

        loads[:cells].all? { |index, count| remaining[index] >= count }
      end

      def apply_load(remaining, loads)
        updated = remaining.dup
        loads[:cells].each { |index, count| updated[index] -= count }
        updated
      end

      def build_feasible_result(result)
        choices = result.fetch(:choices)

        selections = choices.each_with_object({}) do |(point_id, option), map|
          map[point_id] = {
            option_id: option.id,
            kind: option.kind,
            key: option.key,
            fee: option.fee,
            approval_index: option.approval_index
          }
        end

        PlanResult.new(
          feasible: true,
          total_fee: result.fetch(:fee),
          selections: selections,
          layout_reports: build_layout_reports(choices),
          record_routes: build_record_routes(choices),
          search_nodes: @nodes
        )
      end

      def build_layout_reports(choices)
        usage = blank_usage

        @points.each do |point|
          option = choices.fetch(point.id)
          point.records.each do |record|
            effective_key = option.effective_key(record.key)

            @layouts.each do |layout|
              partition = @signatures.fetch(effective_key).fetch(layout.name)
              usage[layout.name][partition][:total] += 1
              usage[layout.name][partition][:categories][record.category] =
                usage[layout.name][partition][:categories].fetch(record.category, 0) + 1
            end
          end
        end

        @layouts.map do |layout|
          {
            name: layout.name,
            partition_count: layout.partition_count,
            partitions: (0...layout.partition_count).map do |partition|
              total_cell = layout.totals.fetch(partition, { capacity: 0, occupied: 0 })
              used_total = usage[layout.name][partition][:total]
              categories = usage[layout.name][partition][:categories].map do |category, used|
                quota_cell = layout.categories.fetch([partition, category])
                {
                  category: category,
                  used: used,
                  capacity: quota_cell[:capacity],
                  occupied: quota_cell[:occupied],
                  headroom: quota_cell[:capacity] - quota_cell[:occupied] - used
                }
              end

              {
                partition: partition,
                total: {
                  used: used_total,
                  capacity: total_cell[:capacity],
                  occupied: total_cell[:occupied],
                  headroom: total_cell[:capacity] - total_cell[:occupied] - used_total
                },
                categories: categories
              }
            end
          }
        end
      end

      def blank_usage
        @layouts.each_with_object({}) do |layout, map|
          map[layout.name] = Hash.new do |partitions, partition|
            partitions[partition] = { total: 0, categories: Hash.new(0) }
          end
        end
      end

      def build_record_routes(choices)
        @points.flat_map do |point|
          option = choices.fetch(point.id)

          point.records.map do |record|
            effective_key = option.effective_key(record.key)
            {
              point_id: point.id,
              original_key: record.key,
              category: record.category,
              value: record.value,
              effective_key: effective_key,
              partitions: @layouts.each_with_object({}) do |layout, map|
                map[layout.name] = @signatures.fetch(effective_key).fetch(layout.name)
              end
            }
          end
        end
      end

      # Auditable infeasibility pack. Every number is recomputable from CRC32
      # routing and the filed quota tables: signed-point overloads, per-option
      # quota violations against the signed baseline, combined package overloads
      # and the all-or-nothing package constraints themselves.
      def build_blockers
        blockers = []
        signed_loads = signed_baseline_loads

        @points.each do |point|
          point.options.each do |option|
            loads = sparse_loads(loads_for(point, option))
            baseline = point.signed? ? empty_baseline : signed_loads
            context = { point_id: point.id, option_id: option.id, signed: point.signed? }
            blockers.concat(load_violations(loads, baseline, context))
          end
        end

        @packages.each do |package|
          combined = combined_package_load(package)
          context = { package_id: package.id }
          blockers.concat(load_violations(combined, signed_loads, context, package_prefix: true))

          blockers << {
            reason: :package_all_or_nothing,
            package_id: package.id,
            members: package.members.dup
          }
        end

        blockers.uniq
      end

      def load_violations(loads, baseline, context, package_prefix: false)
        violations = []

        loads[:missing].each do |(layout_name, partition, category), count|
          violations << blocker(
            :missing_category_quota, layout_name, partition, category,
            0, baseline[[layout_name, partition, category]], count, context
          )
        end

        loads[:cells].each do |index, count|
          layout_name, partition, category = @cell_descriptors.fetch(index)
          layout = layout_named(layout_name)
          headroom = category.nil? ? layout.total_headroom(partition) : layout.category_headroom(partition, category)
          baseline_count = baseline[[layout_name, partition, category]]
          required = count + baseline_count
          next unless headroom < required

          reason = if category.nil?
            package_prefix ? :package_total_capacity_exceeded : :total_capacity_exceeded
          else
            package_prefix ? :package_category_quota_exceeded : :category_quota_exceeded
          end

          violations << blocker(reason, layout_name, partition, category,
                                headroom, baseline_count, required, context)
        end

        violations
      end

      def blocker(reason, layout_name, partition, category, headroom, baseline_count, required, context)
        {
          reason: reason,
          layout: layout_name,
          partition: partition,
          category: category,
          headroom: headroom,
          signed_occupied: baseline_count,
          required: required
        }.merge(context)
      end

      def empty_baseline
        Hash.new(0)
      end

      def layout_named(name)
        @layouts.find { |layout| layout.name == name }
      end

      def signed_baseline_loads
        baseline = Hash.new(0)

        @points.select(&:signed?).each do |point|
          option = point.options.first
          point.records.each do |record|
            effective_key = option.effective_key(record.key)

            @layouts.each do |layout|
              partition = @signatures.fetch(effective_key).fetch(layout.name)
              baseline[[layout.name, partition, nil]] += 1
              baseline[[layout.name, partition, record.category]] += 1
            end
          end
        end

        baseline
      end
    end
  end
end
