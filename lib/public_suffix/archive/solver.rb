# frozen_string_literal: true

# = Public Suffix
#
# Domain name parser based on the Public Suffix List.
#
# Copyright (c) 2009-2026 Simone Carletti <weppos@weppos.net>

module PublicSuffix
  module Archive

    # A consistent, complete assignment of every observation to one rule
    # version and one occurrence day.
    class Witness

      attr_reader :assignments

      def initialize(assignments)
        @assignments = assignments
      end

      def [](observation_id)
        assignments[observation_id.to_s]
      end

      def each(&block)
        assignments.each(&block)
      end

      def versions
        assignments.values.map { |entry| entry[:version] }.uniq
      end

      def dates
        assignments.values.map { |entry| entry[:date] }.uniq
      end

      def version_of(observation_id)
        entry = self[observation_id]
        entry && entry[:version]
      end

      def date_of(observation_id)
        entry = self[observation_id]
        entry && entry[:date]
      end

      def count
        assignments.values.sum { |entry| entry[:observation].count }
      end

      def to_h
        assignments.each_with_object({}) do |(id, entry), hash|
          classification = entry[:classification]
          hash[id] = {
            "version"      => entry[:version].id,
            "date"         => Archive.format_date(entry[:date]),
            "platform"     => classification.platform,
            "tenant"       => classification.tenant,
            "status"       => classification.status.to_s,
            "public_rule"  => classification.public_rule,
            "private_rule" => classification.private_rule,
          }
        end
      end

    end

    # Enumerates feasible full-batch assignments.
    #
    # Observations joined by same-Date receipts form a group. A group picks
    # exactly one complete rule version, which fixes the classification of
    # every member, and one occurrence day shared by all members. The day must
    # fall in the intersection of the members' windows and the chosen
    # version's effective interval. A before receipt orders two groups by
    # their occurrence days.
    class Solver

      Group = Struct.new(:index, :observations, :receipt_ids, keyword_init: true)
      Option = Struct.new(:version, :low, :high, keyword_init: true)
      Edge = Struct.new(:from, :to, :receipt, :receipt_index, :earlier, :later, keyword_init: true)
      Failure = Struct.new(:node, :edges, :reason, keyword_init: true)

      attr_reader :ledger

      def initialize(ledger)
        @ledger = ledger
        @versions = ledger.versions.sort_by(&:index)
        @observation_ids = ledger.observations.map(&:id)
      end

      def solve
        return @solutions if defined?(@solutions)

        groups = build_groups
        options = groups.map { |group| options_for(group) }

        groups.each_with_index do |group, index|
          next unless options[index].empty?

          raise Unsatisfiable, no_candidate_conflict(group)
        end

        edges = build_order_edges(groups)
        self_edges = edges.select { |edge| edge.from == edge.to }
        raise Unsatisfiable, order_conflict(self_edges) unless self_edges.empty?

        @solutions = enumerate(groups, options, edges)

        return @solutions unless @solutions.empty?

        raise Unsatisfiable, diagnose(groups, options, edges)
      end

      private

      def build_groups
        parent = @observation_ids.each_with_object({}) { |id, hash| hash[id] = id }

        find = lambda do |id|
          parent[id] = parent[parent[id]] while parent[id] != parent[id]
          parent[id]
        end
        union = lambda do |left, right|
          left_root = find.call(left)
          right_root = find.call(right)
          parent[right_root] = left_root unless left_root == right_root
        end

        same_receipts = ledger.receipts.select(&:same?)
        same_receipts.each do |receipt|
          members = ledger.resolve_operand(receipt.members, receipt)
          members.each_cons(2) { |left, right| union.call(left.id, right.id) }
        end

        groups = {}
        ledger.observations.each do |obs|
          root = find.call(obs.id)
          groups[root] ||= Group.new(index: groups.size, observations: [], receipt_ids: [])
          groups[root].observations << obs
        end

        same_receipts.each_with_index do |receipt, receipt_index|
          members = ledger.resolve_operand(receipt.members, receipt)
          next if members.empty?

          groups[find.call(members.first.id)].receipt_ids << receipt_index
        end

        groups.values
      end

      def options_for(group)
        fixed_dates = fixed_dates_for(group)
        pinned = group.observations.filter_map(&:version).uniq

        versions = @versions
        versions = versions.select { |version| pinned.include?(version.id) } unless pinned.empty?

        versions.filter_map do |version|
          low, high = interval_for(group, version, fixed_dates)
          next if low.nil? || high.nil? || low > high

          Option.new(version: version, low: low, high: high)
        end
      end

      def fixed_dates_for(group)
        proofs = group.observations.filter_map do |obs|
          ledger.date_proofs[obs.id] ||
            (obs.batch && ledger.date_proofs[obs.batch]) ||
            obs.date
        end
        group.receipt_ids.each do |receipt_index|
          receipt = ledger.receipts[receipt_index]
          proofs << ledger.date_proofs[receipt.id] if ledger.date_proofs[receipt.id]
          proofs << receipt.date if receipt.date
        end

        if proofs.empty? && unbounded_group?(group)
          observation = group.observations.min_by(&:index)
          raise Error, "observation `#{observation.id}` has no bounded occurrence date"
        end

        proofs.map { |value| Archive.parse_date(value) }.uniq
      end

      def unbounded_group?(group)
        group.observations.all? { |obs| obs.window_from.nil? || obs.window_to.nil? }
      end

      def interval_for(group, version, fixed_dates)
        lower_bounds = group.observations.filter_map(&:window_from)
        upper_bounds = group.observations.filter_map(&:window_to)

        low  = lower_bounds.max
        high = upper_bounds.min

        low  = [low, version.effective_from].compact.max
        high = [high, version.effective_to].compact.min

        unless fixed_dates.empty?
          low  = [low, fixed_dates.min].compact.max
          high = [high, fixed_dates.max].compact.min
        end

        [low, high]
      end

      def build_order_edges(groups)
        group_for = {}
        groups.each { |group| group.observations.each { |obs| group_for[obs.id] = group.index } }

        edges = []
        ledger.receipts.each_with_index do |receipt, receipt_index|
          next unless receipt.before?

          earlier = ledger.resolve_operand(receipt.earlier, receipt).map(&:id).uniq
          later   = ledger.resolve_operand(receipt.later, receipt).map(&:id).uniq

          earlier.each do |left|
            later.each do |right|
              next if left == right

              edges << Edge.new(
                from: group_for[left], to: group_for[right],
                receipt: receipt, receipt_index: receipt_index,
                earlier: left, later: right
              )
            end
          end
        end
        edges
      end

      def enumerate(groups, options, edges)
        combinations = options.reduce([[]]) do |acc, group_options|
          acc.flat_map do |prefix|
            group_options.map { |option| prefix + [option] }
          end
        end

        if combinations.size > ledger.limit
          raise TooManySolutions, "more than #{ledger.limit} candidate rule-version assignments"
        end

        results = combinations.map do |combination|
          schedule(groups, combination, edges)
        end

        @results = results
        @combinations = combinations
        results.grep(Witness)
      end

      MIN_DAY = Date.new(1, 1, 1).jd
      MAX_DAY = Date.new(9999, 12, 31).jd

      # Assigns one occurrence day to every group, respecting precedence.
      #
      # An edge a -> b requires date(a) < date(b). A backward pass computes
      # the latest admissible day of each node; choosing those days satisfies
      # every edge at once. The pass also detects the earliest node whose own
      # upper bound is undercut and records the edge that forced it.
      def schedule(groups, combination, edges)
        intervals = combination.map { |option| [day_of(option.low), day_of(option.high)] }
        adjacency = Hash.new { |hash, key| hash[key] = [] }
        indegree = Array.new(groups.size, 0)

        edges.each do |edge|
          adjacency[edge.from] << edge
          indegree[edge.to] += 1
        end

        order = topological_order(adjacency, indegree, groups.size)
        return Failure.new(node: nil, edges: [], reason: :cycle) unless order

        latest = Array.new(groups.size, MAX_DAY)
        order.reverse_each do |node|
          high = intervals[node][1]
          bound = high || MAX_DAY
          forcing = nil
          adjacency[node].each do |edge|
            candidate = latest[edge.to] - 1
            if candidate < bound
              bound = candidate
              forcing = edge
            end
          end
          latest[node] = bound
          low = intervals[node][0]
          if low && bound < low
            return Failure.new(node: node, edges: forcing ? [forcing] : [], reason: :order)
          end
        end

        dates = latest.map { |day| Date.jd(day) }
        build_witness(groups, combination, dates)
      end

      def day_of(date)
        date ? date.jd : nil
      end


      def topological_order(adjacency, indegree, size)
        queue = (0...size).select { |node| indegree[node].zero? }
        order = []
        seen = 0

        until queue.empty?
          node = queue.shift
          order << node
          seen += 1
          adjacency[node].each do |edge|
            indegree[edge.to] -= 1
            queue << edge.to if indegree[edge.to].zero?
          end
        end

        seen == size ? order : nil
      end

      def build_witness(groups, combination, dates)
        assignments = {}
        groups.each_with_index do |group, index|
          option = combination[index]
          version = option.version
          date = dates[index]

          group.observations.each do |obs|
            assignments[obs.id] = {
              observation:    obs,
              version:        version,
              date:           date,
              classification: version.rule_set.classify(obs.host),
            }
          end
        end
        Witness.new(assignments)
      end

      def no_candidate_conflict(group)
        earliest = group.observations.min_by(&:index)
        Conflict.new(
          reason:       :no_candidate,
          observations: [earliest.id],
          receipts:     group.receipt_ids.map { |index| ledger.receipts[index].id },
          message:      "observation `#{earliest.id}` cannot be satisfied by any complete rule version in its window"
        )
      end

      def order_conflict(edges)
        observations = edges.flat_map { |edge| [edge.earlier, edge.later] }.uniq
        earliest = ledger.observations.select { |obs| observations.include?(obs.id) }.min_by(&:index)
        receipts = edges.map { |edge| edge.receipt.id }.uniq

        Conflict.new(
          reason:       :order,
          observations: [earliest.id],
          receipts:     receipts,
          message:      "receipts #{receipts.map { |id| "`#{id}`" }.join(', ')} require an impossible chronological order"
        )
      end

      def diagnose(groups, options, edges)
        cycle = find_cycle(edges)
        return order_conflict(cycle) if cycle

        groups.each_with_index do |group, index|
          next unless options[index].empty?

          return no_candidate_conflict(group)
        end

        failure = order_failure(groups)
        return failure if failure

        Conflict.new(
          reason:       :exhausted,
          observations: ledger.observations.map(&:id),
          receipts:     ledger.receipts.map(&:id),
          message:      "no complete assignment satisfies all receipts and date proofs"
        )
      end

      # Reports the earliest observation whose window cannot accommodate the
      # precedence forced by before receipts.
      def order_failure(groups)
        failures = Array(@results).grep(Failure)
        failure = failures.min_by do |entry|
          next Float::INFINITY if entry.node.nil?

          groups[entry.node].observations.map(&:index).min
        end
        return nil if failure.nil? || failure.node.nil?

        group = groups[failure.node]
        observation = group.observations.min_by(&:index)
        conflicts = failure.edges
        Conflict.new(
          reason:       :order,
          observations: [observation.id],
          receipts:     conflicts.map { |edge| edge.receipt.id }.uniq,
          message:      "observation `#{observation.id}` cannot occur on the day required by its order receipts"
        )
      end

      def find_cycle(edges)
        adjacency = {}
        edges.each { |edge| (adjacency[edge.from] ||= []) << edge }
        state = {}
        stack = []

        walk = lambda do |node|
          return nil if state[node] == :done
          if state[node] == :active
            position = stack.index { |edge| edge.from == node }
            return stack[position..]
          end

          state[node] = :active
          adjacency.fetch(node, []).each do |edge|
            stack.push(edge)
            found = walk.call(edge.to)
            return found if found

            stack.pop
          end
          state[node] = :done
          nil
        end

        adjacency.keys.each do |node|
          found = walk.call(node)
          return found if found
        end
        nil
      end

    end

    # Describes why no complete witness exists.
    class Conflict

      attr_reader :reason, :observations, :receipts, :message

      def initialize(reason:, observations:, receipts:, message:)
        @reason       = reason
        @observations = observations
        @receipts     = receipts
        @message      = message
      end

      def to_h
        {
          "reason"       => reason.to_s,
          "observations" => observations,
          "receipts"     => receipts,
          "message"      => message,
        }
      end

    end

    # Raised internally when the constraints cannot be met.
    class Unsatisfiable < Error

      attr_reader :conflict

      def initialize(conflict)
        @conflict = conflict
        super(conflict.message)
      end

    end

  end
end
