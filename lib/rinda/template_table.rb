# frozen_string_literal: false
require 'set'
require_relative 'tuplespace' unless defined?(Rinda::TupleSpace)

module Rinda

  ##
  # Chooses a common table of Rinda templates for one or more shifts.
  #
  # A shift is a set of local tuples together with the occurrence numbers it
  # is allowed to submit.  The candidates are templates with a cost.  A table
  # is deliverable when, for every shift, the union of the complete
  # TupleSpace#read_all results of the selected templates is exactly the
  # approved occurrence set of that shift, with every occurrence occurring
  # once and only once.  Templates that find no tuple in a shift are allowed.
  #
  # The planner never writes tuples into the supplied spaces and never uses a
  # template that is not in the candidate list.  The occurrence number of a
  # tuple is metadata used only to inspect read_all results; it is not used to
  # manufacture a template.
  #
  #   shift1 = {
  #     :name => 'day',
  #     :tuples => [
  #       [:box, 'north', 10, 'A'],
  #       [:box, 'north', 20, 'B'],
  #       [:box, 'south', 10, 'C'],
  #       [:box, 'south', 20, 'D'],
  #     ],
  #     :approved => %w[A B C]
  #   }
  #   shift2 = {
  #     :name => 'night',
  #     :tuples => [
  #       [:box, 'north', 10, 'A'],
  #       [:box, 'north', 20, 'B'],
  #       [:box, 'north', 30, 'E'],
  #       [:box, 'south', 10, 'C'],
  #     ],
  #     :approved => %w[A B C]
  #   }
  #   candidates = [
  #     [:box, 'north', nil, nil],
  #     [:box, nil, 10, nil],
  #     [:box, 'south', 10, nil],
  #     [:box, 'north', 20, nil],
  #   ]
  #   costs = [1, 1, 3, 4]
  #
  #   plan = Rinda::TemplateTable.plan(
  #     :shifts => [shift1, shift2],
  #     :candidates => candidates,
  #     :costs => costs
  #   )
  #   plan.feasible?           # => true
  #   plan.candidate_numbers   # => [2, 4]
  #   plan.cost                # => 5
  #
  # The occurrence number defaults to the last array element or to a Hash
  # tuple field named "occurrence", "occurrence_id", "发生号", "seq", or "id".
  # Pass +:occurrence+ as an Integer index, a String/Symbol Hash key, or a
  # Proc to use another position.

  class TemplateTable

    ##
    # A local space used to evaluate frozen tuples without starting a keeper
    # thread for their far-future entries.

    class LocalTupleSpace < Rinda::TupleSpace # :nodoc:
      private

      def start_keeper
        nil
      end
    end

    ##
    # One candidate template and its cost.  +number+ is one-based and follows
    # the order in which the candidate was supplied.

    class Candidate
      attr_reader :number, :index, :template, :cost

      def initialize(template, cost=1, number=nil, index=nil)
        @template = template.is_a?(Rinda::TemplateEntry) ? template.value : template
        @template = @template.value if @template.is_a?(Rinda::Template)
        @cost = cost
        @number = number
        @index = index
      end

      ##
      # The raw template value handed to TupleSpace#read_all.

      def value
        @template
      end

      def to_h
        {
          :number => @number,
          :index => @index,
          :template => @template,
          :cost => @cost
        }
      end

      alias to_hash to_h
    end

    ##
    # One complete read_all result for a selected template in one shift.

    class Batch
      attr_reader :candidate_number, :template, :tuples

      def initialize(candidate_number, template, tuples)
        @candidate_number = candidate_number
        @template = template
        @tuples = tuples
      end

      def empty?
        @tuples.empty?
      end

      def size
        @tuples.size
      end

      def to_h
        {
          :candidate_number => @candidate_number,
          :template => @template,
          :tuples => @tuples,
          :empty => empty?
        }
      end

      alias to_hash to_h
    end

    ##
    # The result of a planning attempt.  An infeasible plan still carries the
    # observed read_all results and evidence, so a caller can report why no
    # common table exists.

    class Plan
      attr_reader :candidate_numbers, :indices, :cost, :shifts, :candidates,
                  :evidence, :read_results

      def initialize(feasible, candidate_numbers, indices, cost, shifts,
                     candidates, evidence, read_results)
        @feasible = feasible
        @candidate_numbers = candidate_numbers.freeze
        @indices = indices.freeze
        @cost = cost
        @shifts = shifts
        @candidates = candidates
        @evidence = evidence
        @read_results = read_results
        @batches = nil
      end

      ##
      # True when the selected table may be handed to the archive step.

      def feasible?
        @feasible
      end

      alias deliverable? feasible?

      ##
      # True when the selected table may be handed to the archive step.

      def ok?
        feasible?
      end

      ##
      # The selected Candidate objects, in candidate-number order.

      def selected_candidates
        @indices.map { |i| @candidates[i] }
      end

      ##
      # The selected raw template values, in candidate-number order.

      def templates
        selected_candidates.map { |candidate| candidate.value }
      end

      ##
      # All batches grouped by shift name.  A selected template that found no
      # tuple still has an empty batch; the archive step can skip it.

      def batches
        @batches ||= begin
          result = {}
          @shifts.each_with_index do |shift, si|
            result[shift[:name]] = batches_for_index(si)
          end
          result
        end
      end

      def batch
        batches
      end

      ##
      # Batches for a shift, selected by name, one-based shift number, or the
      # shift's index.

      def batches_for(shift)
        batches_for_index(shift_index(shift))
      end

      ##
      # The complete read_all result for one candidate and one shift.  This is
      # a snapshot of the local TupleSpace at planning time.

      def read_result(shift, candidate_number)
        si = shift_index(shift)
        ci = candidate_number - 1
        unless ci >= 0 && ci < @candidates.size
          raise ArgumentError, "candidate number out of range: #{candidate_number.inspect}"
        end
        @read_results[si][ci][:tuples]
      end

      def results_for(shift)
        si = shift_index(shift)
        result = {}
        @candidates.each_with_index do |candidate, ci|
          result[candidate.number] = @read_results[si][ci][:tuples]
        end
        result
      end

      ##
      # Occurrences returned by the selected table for +shift+, in batch order.

      def occurrences_for(shift)
        si = shift_index(shift)
        @indices.flat_map do |ci|
          @read_results[si][ci][:occurrences]
        end
      end

      ##
      # The occurrences returned for every selected template, grouped by
      # shift name.

      def all_occurrences
        @shifts.each_with_object({}) do |shift, result|
          result[shift[:name]] = occurrences_for(shift[:name])
        end
      end

      def to_h
        {
          :feasible => feasible?,
          :candidate_numbers => @candidate_numbers,
          :indices => @indices,
          :cost => @cost,
          :templates => templates,
          :batches => batches.map { |name, list| [name, list.map(&:to_h)] }.to_h,
          :evidence => @evidence
        }
      end

      alias to_hash to_h

      def numbers
        @candidate_numbers
      end

      alias candidate_ids numbers
      alias chosen numbers

      def to_a
        @candidate_numbers
      end

      ##
      # The complete archive payload for a shift: one entry per selected
      # template, each entry the full read_all result.  Empty results stay in
      # the payload so the archive can record that the template was consulted
      # but found nothing.  This method does not remove tuples from the
      # TupleSpace.

      def archive_for(shift)
        batches_for(shift).map do |batch|
          {
            :candidate_number => batch.candidate_number,
            :template => batch.template,
            :tuples => batch.tuples
          }
        end
      end

      private

      def batches_for_index(si)
        @indices.map do |ci|
          candidate = @candidates[ci]
          Batch.new(candidate.number, candidate.value,
                    @read_results[si][ci][:tuples])
        end
      end

      def shift_index(shift)
        name = shift
        index = @shifts.index { |s| s[:name] == name }
        index ||= @shifts.index { |s| s[:name].to_s == name.to_s }
        index ||= name if name.is_a?(Integer) && name >= 0 && name < @shifts.size
        if index.nil? && shift.is_a?(Integer)
          one_based = shift - 1
          index = @shifts.index { |s| s[:number] == shift }
          index ||= one_based if one_based >= 0 && one_based < @shifts.size
        end
        raise ArgumentError, "unknown shift: #{shift.inspect}" if index.nil?
        index
      end
    end

    ##
    # A common table of templates for two or more shifts.
    #
    # Use Rinda::TemplateTable.plan to choose the cheapest table whose complete
    # read_all results cover each shift's approved occurrences exactly once.
    #
    #   plan = Rinda::TemplateTable.plan(
    #     :shifts => [
    #       { :name => "day", :tuples => [...], :approved => ["A", "B", "C"] },
    #       { :name => "night", :tuples => [...], :approved => ["A", "B", "C"] },
    #     ],
    #     :candidates => [
    #       [:box, "north", nil, nil],
    #       [:box, nil, 10, nil],
    #       [:box, "south", 10, nil],
    #       [:box, "north", 20, nil],
    #     ],
    #     :costs => [1, 1, 3, 4]
    #   )
    #
    # Returns a Plan.  When Plan#feasible? is false, Plan#evidence describes
    # the missing, duplicated, or out-of-scope occurrences observed in the
    # complete read_all results; the planner never reports a partial table as
    # deliverable.
    #
    # See the class documentation for accepted keys.
    #
    # Accepted shift keys are :name, :approved (or :approved_occurrences,
    # :approved_numbers), :tuples (or :local_tuples, :occ), and :tuplespace
    # (or :tuple_space, :ts, :space).  When only :tuples is given a private
    # local TupleSpace is filled from them.  When :tuplespace is given it is
    # read as-is; :tuples may still be supplied as the frozen local universe
    # for evidence.
    #
    # Candidates may be raw Array/Hash templates, Rinda::Template objects,
    # TemplateEntry objects, Candidate objects, or Hashes with :template and
    # :cost.  Costs may also be given separately with :costs (or
    # :candidate_costs).  A missing cost is one.

    def self.plan(options={})
      new(options).plan
    end

    class << self
      alias solve plan
      alias choose plan
      alias table plan
      alias select_table plan
      alias cheapest plan
      alias best plan
      alias plan_table plan
      alias template_table plan
      alias read_table plan
      alias archive_table plan
    end

    def initialize(options={})
      unless options.is_a?(Hash)
        raise ArgumentError, 'options must be a Hash'
      end
      @options = options
      @occurrence_locator = options[:occurrence]
      @shifts = normalize_shifts(options)
      @candidates = normalize_candidates(options)
      @read_results = []
      @search_nodes = 0
      @max_search_nodes = options[:max_search_nodes] || 5_000_000
    end

    ##
    # Returns a Plan; check Plan#feasible? before using it.

    def plan
      prepare
      best = search
      if best
        indices, cost = best
        numbers = indices.map { |i| @candidates[i].number }
        Plan.new(true, numbers, indices, cost, @shifts, @candidates, nil,
                 @read_results)
      else
        Plan.new(false, [], [], nil, @shifts, @candidates, evidence,
                 @read_results)
      end
    end

    alias solve plan
    alias choose plan
    alias table plan
    alias select_table plan
    alias cheapest plan
    alias best plan
    alias plan_table plan
    alias template_table plan
    alias read_table plan
    alias archive_table plan

    private

    def prepare
      @read_results = @shifts.map do |shift|
        @candidates.map do |candidate|
          begin
            tuples = shift[:tuplespace].read_all(candidate.value)
          rescue TypeError => error
            raise ArgumentError, "candidate #{candidate.number}: #{error.message}"
          end
          tuples = tuples.map { |tuple| unwrap_tuple(tuple) }
          occurrences = tuples.map do |tuple|
            occurrence_of(tuple, shift)
          end
          { :tuples => tuples, :occurrences => occurrences }
        end
      end

      @shifts.each do |shift|
        approved = shift[:approved]
        set = Set.new(approved)
        if approved.size != set.size
          raise ArgumentError, "shift #{shift[:name].inspect}: duplicate approved occurrence"
        end
        shift[:approved_set] = set
      end
    end

    def search
      build_slot_index
      @best_cost = nil
      @best_indices = nil
      @slot_candidates = Array.new(@slot_count) { [] }
      @harmless_zero = []
      @candidate_masks = Array.new(@candidates.size, 0)
      @candidate_ok = Array.new(@candidates.size, false)

      build_candidate_masks
      @covered_min_cost = {}

      dfs(0, [], 0)
      if @best_cost
        [@best_indices, @best_cost]
      end
    end

    def build_slot_index
      @slot_index = {}
      @slot_count = 0
      @shifts.each_with_index do |shift, si|
        shift[:approved].each do |occurrence|
          key = [si, occurrence]
          next if @slot_index.key?(key)
          @slot_index[key] = @slot_count
          @slot_count += 1
        end
      end
      @universe_mask = (1 << @slot_count) - 1
    end

    def build_candidate_masks
      @candidates.each do |candidate|
        ci = candidate.index
        mask = 0
        ok = true
        @shifts.each_with_index do |shift, si|
          occurrences = @read_results[si][ci][:occurrences]
          local = {}
          occurrences.each do |occurrence|
            if local.key?(occurrence)
              ok = false
              break
            end
            local[occurrence] = true
            unless shift[:approved_set].include?(occurrence)
              ok = false
              break
            end
          end
          break unless ok
          local.each_key do |occurrence|
            mask |= (1 << @slot_index[[si, occurrence]])
          end
        end
        next unless ok
        @candidate_ok[ci] = true
        @candidate_masks[ci] = mask
        if mask == 0
          @harmless_zero << ci if candidate.cost == 0
        else
          @slot_count.times do |bit|
            next unless mask & (1 << bit) != 0
            @slot_candidates[bit] << ci
          end
        end
      end
    end

    def dfs(covered, selected, cost)
      @search_nodes += 1
      if @search_nodes > @max_search_nodes
        raise ArgumentError, 'template search exceeded max_search_nodes'
      end
      if @best_cost && cost > @best_cost
        return
      end
      seen = @covered_min_cost[covered]
      if seen && cost > seen
        return
      end
      @covered_min_cost[covered] = cost

      if covered == @universe_mask
        record_solution(selected, cost)
        return
      end

      uncovered = @universe_mask & ~covered
      return if @best_cost && !might_improve?(covered, uncovered, cost)

      bit = first_uncovered_bit(uncovered)
      candidates = @slot_candidates[bit]
      candidates.each do |ci|
        mask = @candidate_masks[ci]
        next unless mask & covered == 0
        dfs(covered | mask, selected + [ci], cost + @candidates[ci].cost)
      end
    end

    def first_uncovered_bit(uncovered)
      bit = 0
      while uncovered & (1 << bit) == 0
        bit += 1
      end
      bit
    end

    def might_improve?(covered, uncovered, cost)
      bit = first_uncovered_bit(uncovered)
      minimum = nil
      @slot_candidates[bit].each do |ci|
        next unless @candidate_masks[ci] & covered == 0
        candidate_cost = @candidates[ci].cost
        minimum = candidate_cost if minimum.nil? || candidate_cost < minimum
      end
      return true if minimum.nil?
      cost + minimum <= @best_cost
    end

    def record_solution(selected, cost)
      indices = selected.sort
      harmless = @harmless_zero
      if indices.any?
        max = indices.max
        harmless.each do |ci|
          indices << ci if ci < max && !indices.include?(ci)
        end
        indices.sort!
      end
      if @best_cost.nil? || cost < @best_cost ||
         (cost == @best_cost && (indices <=> @best_indices) < 0)
        @best_cost = cost
        @best_indices = indices
      end
    end

    def evidence
      result = {
        :missing => [],
        :duplicates => [],
        :out_of_scope => [],
        :coverage => {},
        :reason => nil,
        :conflicts => []
      }
      @shifts.each_with_index do |shift, si|
        coverage = Hash.new { |hash, key| hash[key] = [] }
        within = Hash.new { |hash, key| hash[key] = [] }
        @read_results[si].each_with_index do |read_result, ci|
          local = Hash.new(0)
          read_result[:occurrences].each do |occurrence|
            local[occurrence] += 1
            coverage[occurrence] << @candidates[ci].number
          end
          local.each do |occurrence, count|
            within[occurrence] << [@candidates[ci].number, count] if count > 1
          end
        end
        shift[:coverage] = coverage

        approved = shift[:approved_set]
        approved.each do |occurrence|
          if coverage[occurrence].empty?
            reason = if shift[:universe_known] && !shift[:universe][occurrence]
                       :not_in_tuplespace
                     else
                       :uncovered
                     end
            result[:missing] << {
              :shift => shift[:name],
              :occurrence => occurrence,
              :reason => reason
            }
          elsif coverage[occurrence].size > 1 || within[occurrence].any?
            result[:duplicates] << {
              :shift => shift[:name],
              :occurrence => occurrence,
              :candidate_numbers => coverage[occurrence],
              :within_candidate => within[occurrence].dup
            }
          end
        end

        coverage.each do |occurrence, numbers|
          next if approved.include?(occurrence)
          reason = if shift[:universe_known] && shift[:universe][occurrence]
                     :approved_missing
                   else
                     :not_approved
                   end
          result[:out_of_scope] << {
            :shift => shift[:name],
            :occurrence => occurrence,
            :candidate_numbers => numbers.dup,
            :reason => reason
          }
        end

        result[:coverage][shift[:name]] = coverage.each_with_object({}) do |(occurrence, numbers), hash|
          hash[occurrence] = numbers.dup
        end
      end
      result[:reason] = if result[:missing].any?
                          :missing
                        elsif result[:duplicates].any?
                          :duplicate
                        elsif result[:out_of_scope].any?
                          :out_of_scope
                        else
                          :no_common_table
                        end
      result[:conflicts] = result[:duplicates] + result[:out_of_scope]
      result
    end

    def normalize_shifts(options)
      raw = if options.key?(:shifts)
              options[:shifts]
            elsif options.key?('shifts')
              options['shifts']
            elsif options.key?(:approved) || options.key?('approved')
              [options]
            else
              raise ArgumentError, 'missing :shifts (or :tuples and :approved)'
            end

      specs = case raw
              when Hash
                if shift_hash?(raw)
                  [raw]
                else
                  raw.map do |name, spec|
                    if spec.is_a?(Hash)
                      spec = spec.dup
                      spec[:name] = name unless spec.key?(:name) || spec.key?('name')
                      spec
                    else
                      raise ArgumentError, "shift #{name.inspect} must be a Hash"
                    end
                  end
                end
              when Array
                raw
              else
                raise ArgumentError, ':shifts must be a Hash or Array'
              end

      specs.each_with_index.map do |spec, i|
        normalize_shift(spec, i)
      end
    end

    def shift_hash?(value)
      keys = value.keys.map(&:to_s)
      approval = %w[approved approved_occurrences approved_numbers occurrences]
      tuples = %w[tuples local_tuples occ entries occurrences]
      (keys & approval).any? || (keys & tuples).any?
    end

    def normalize_shift(spec, index)
      unless spec.is_a?(Hash)
        raise ArgumentError, "shift #{index + 1} must be a Hash"
      end
      name = fetch(spec, :name, :label, :id, :shift)
      name = "shift-#{index + 1}" if name.nil?
      approved = fetch(spec, :approved, :approved_occurrences,
                       :approved_numbers)
      approved = fetch(spec, :occurrences) if approved.nil?
      raise ArgumentError, "shift #{name.inspect}: missing approved occurrences" if approved.nil?
      approved = approved.to_a if approved.is_a?(Set)
      unless approved.respond_to?(:to_a)
        raise ArgumentError, "shift #{name.inspect}: approved occurrences must be enumerable"
      end
      approved = approved.to_a

      tuples = fetch(spec, :tuples, :local_tuples, :entries, :occ)
      tuples = fetch(spec, :occurrences) if tuples.nil?
      space = fetch(spec, :tuplespace, :tuple_space, :ts, :space)
      universe_known = !tuples.nil?

      if space.nil?
        raise ArgumentError, "shift #{name.inspect}: missing tuples or tuplespace" if tuples.nil?
        space = LocalTupleSpace.new
        tuples.each { |tuple| space.write(unwrap_tuple(tuple)) }
      end
      unless space.respond_to?(:read_all)
        raise ArgumentError, "shift #{name.inspect}: tuplespace must respond to read_all"
      end

      shift = {
        :name => name,
        :number => index + 1,
        :approved => approved,
        :tuples => tuples,
        :tuplespace => space,
        :universe_known => universe_known
      }

      if tuples
        universe = {}
        tuples.each_with_index do |tuple, ti|
          occurrence = occurrence_of(unwrap_tuple(tuple), shift)
          universe[occurrence] = true
        rescue ArgumentError => error
          raise ArgumentError, "shift #{name.inspect}: tuple #{ti} #{error.message}"
        end
        shift[:universe] = universe
      end

      shift
    end

    def normalize_candidates(options)
      raw = fetch(options, :candidates, :templates, :candidate_templates)
      raise ArgumentError, 'missing :candidates' if raw.nil?
      unless raw.respond_to?(:to_a)
        raise ArgumentError, ':candidates must be enumerable'
      end
      raw = raw.to_a
      costs = fetch(options, :costs, :candidate_costs, :template_costs, :fees)
      if costs && !costs.respond_to?(:to_a)
        raise ArgumentError, ':costs must be enumerable'
      end
      costs = costs.to_a if costs

      raw.each_with_index.map do |candidate, index|
        template, cost = normalize_candidate(candidate, index, costs)
        if costs && cost.nil?
          raise ArgumentError, "missing cost for candidate #{index + 1}"
        end
        cost = 1 if cost.nil?
        unless cost.is_a?(Numeric) && !(Float === cost && !cost.finite?) && cost >= 0
          raise ArgumentError, "candidate #{index + 1}: cost must be a non-negative finite number"
        end
        if template.is_a?(Rinda::TemplateEntry)
          template = template.value
        elsif template.is_a?(Rinda::Template)
          template = template.value
        end
        unless template.is_a?(Array) || template.is_a?(Hash)
          raise ArgumentError, "candidate #{index + 1}: template must be an Array, Hash, Rinda::Template, or TemplateEntry"
        end
        Candidate.new(template, cost, index + 1, index)
      end
    end

    def normalize_candidate(candidate, index, costs)
      if candidate.is_a?(Candidate)
        [candidate.template, candidate.cost]
      elsif candidate.is_a?(Hash) &&
            (candidate.key?(:template) || candidate.key?('template'))
        template = fetch(candidate, :template)
        cost = fetch(candidate, :cost, :fee, :price)
        cost ||= costs[index] if costs
        [template, cost]
      else
        [candidate, costs ? costs[index] : nil]
      end
    end

    def occurrence_of(tuple, shift)
      locator = @occurrence_locator
      value = unwrap_tuple(tuple)
      case locator
      when Proc
        if locator.arity == 2
          locator.call(value, shift[:name])
        else
          locator.call(value)
        end
      when Integer
        unless value.is_a?(Array)
          raise ArgumentError, "occurrence index #{locator.inspect} requires an Array tuple"
        end
        if locator >= value.size || locator < -value.size
          raise ArgumentError, "occurrence index #{locator} is outside a tuple of size #{value.size}"
        end
        value[locator]
      when String, Symbol
        key = locator.to_s
        unless value.is_a?(Hash)
          raise ArgumentError, "occurrence key #{locator.inspect} requires a Hash tuple"
        end
        unless value.key?(key)
          raise ArgumentError, "tuple has no occurrence key #{locator.inspect}"
        end
        value[key]
      when nil
        default_occurrence(value)
      else
        raise ArgumentError, "invalid occurrence locator: #{locator.inspect}"
      end
    end

    def default_occurrence(tuple)
      if tuple.is_a?(Array)
        raise ArgumentError, 'tuple is empty' if tuple.empty?
        tuple[-1]
      elsif tuple.is_a?(Hash)
        %w[occurrence occurrence_id 发生号 seq id].each do |key|
          return tuple[key] if tuple.key?(key)
        end
        raise ArgumentError, 'Hash tuple has no occurrence field (pass :occurrence)'
      else
        raise ArgumentError, 'tuple must be an Array or Hash'
      end
    end

    def unwrap_tuple(tuple)
      if tuple.is_a?(Rinda::TupleEntry)
        tuple.value
      elsif tuple.is_a?(Rinda::Tuple) && !tuple.is_a?(Rinda::Template)
        tuple.value
      else
        tuple
      end
    end

    def fetch(hash, *keys)
      keys.each do |key|
        return hash[key] if hash.key?(key)
        string_key = key.to_s
        return hash[string_key] if hash.key?(string_key)
      end
      nil
    end
  end
end
